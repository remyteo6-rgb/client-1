import os
import time
import re
import gzip
import uuid
import json
import unicodedata
import copy
import threading
import hmac
import hashlib
import queue
import secrets
import psycopg2
import psycopg2.extras
import openpyxl
from datetime import datetime, timedelta
from functools import wraps
from urllib.parse import urlparse
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from flask import Flask, render_template, request, redirect, url_for, flash, g, abort, session, Response, jsonify
import bareme
import formation
import compte_rendu
import parser as _parser
from parser import (
    _normalize_tag, _detect_adverse_token, _scoring_events,
    ZONE_GOLD_CHOICES,
    compute_touches_page,
    compute_discipline,
    compute_team_discipline_counts,
    parse_sportscode_xml, aggregate_match_stats, aggregate_zones, CATEGORY_SECTIONS,
    SECTION_ICONS, SECTION_HELP, CATEGORY_HELP, generate_highlights, compute_radar_metrics,
    compute_score, compute_phase_timing, compute_points_par_quart,
    compute_player_attack_table, compute_player_defense_table, compute_player_ruck_table,
    compute_player_bilan_table, compute_player_activity, _new_convention_player_names,
    compute_overview_dashboard, compute_squad_season_stats,
    compute_possession_log, compute_possession_summary, compute_possession_board, possession_tone,
    POSSESSION_BOARD,
    SQUAD_ROSTER, SQUAD_POSITION_ORDER, is_jiff,
    compute_player_comparison,
    TRAINING_TAXONOMY, group_training_sessions_by_period,
    PHASE_ICONS, PHASE_HELP, compute_match_baseline,
    compute_player_season_baselines, build_player_cards, order_rows_by_reference_order,
    composition_ordered_names, _composition_name_score, _name_key,
    player_row_order,
    compute_momentum, render_momentum_svg, compute_score_timeline, render_score_timeline_svg,
    compute_season_score_evolution, render_season_score_svg, render_season_tranches_svg,
    compute_melees_page,
    compute_zone_gold_log, compute_new_convention_tries, compute_new_convention_score,
    compute_new_convention_overview, compute_csc, compute_bilan_attaque, gold_points_par_entree_matchs,
    compute_bilan_defense,
)
from parser_ubb import parse_ubb_xml, compute_ubb_overview
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "data", "uploads")
# Base de données PostgreSQL persistante (Neon, ou toute autre base Postgres gratuite).
# À définir dans les variables d'environnement Render sous le nom DATABASE_URL.
# Exemple de valeur : postgresql://user:motdepasse@hote.neon.tech/rugby?sslmode=require
DATABASE_URL = os.environ.get("DATABASE_URL")
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")
app.config["MAX_CONTENT_LENGTH"] = 30 * 1024 * 1024  # 30MB max upload
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=365)  # reste connecté tant qu'on ne se déconnecte pas (1 an)
# Cookie de session : illisible par les scripts de la page, non transmis aux sites tiers,
# et réservé au HTTPS une fois en ligne (en local, le site tourne en http).
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
LOCAL_DEV = os.environ.get("FLASK_SECRET_KEY") == "devsecret" or os.environ.get("LOCAL_DEV") == "1"
if app.secret_key == "dev-secret-change-me" and not LOCAL_DEV:
    # SECRET_KEY absente en ligne : la valeur par défaut est publique (dans le code), n'importe qui
    # pourrait fabriquer un cookie de session valide. On en tire une au hasard (les sessions sautent
    # à chaque redémarrage, ce qui est gênant mais sans danger) et on le dit dans les journaux.
    app.secret_key = secrets.token_hex(32)
    print("ATTENTION : SECRET_KEY non définie, clé aléatoire utilisée (définis-la dans les variables Render).", flush=True)
app.config["SESSION_COOKIE_SECURE"] = not LOCAL_DEV
# Les fichiers statiques portent déjà un ?v=... qui change à chaque mise en ligne : le
# navigateur peut donc les garder longtemps en cache sans risque d'afficher une vieille version.
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = timedelta(days=365)
ASSET_VERSION = str(int(time.time()))  # change à chaque redémarrage : force le navigateur à
                                        # retélécharger le CSS/JS au lieu de garder une vieille
                                        # version en cache après un déploiement.
# Identité du club : seules ces 2 variables (+ le fichier static/logo.png) changent d'une
# copie du site à l'autre pour un autre club. CLUB_NAME = nom court utilisé dans le texte des
# pages ("Ce que {{ CLUB_NAME }} a fait..."), CLUB_FULL_NAME = nom complet affiché dans le
# logo/titre du site. Définis-les dans les variables d'environnement Render pour un nouveau
# client plutôt que de les changer dans le code.
CLUB_NAME = os.environ.get("CLUB_NAME", "Nice")
CLUB_FULL_NAME = os.environ.get("CLUB_FULL_NAME", "Nissa Rugby")
# Identifiants du compte ADMIN (peut tout faire : importer/supprimer un match, modifier
# la composition, sauvegarder/restaurer...). Définis ADMIN_EMAIL / ADMIN_PASSWORD dans les
# variables d'environnement Render — sinon ces valeurs par défaut (à changer !) sont utilisées.
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@nissarugby.fr")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "changeme")
ADMIN_PASSWORD_PAR_DEFAUT = ADMIN_PASSWORD == "changeme"
# Connexion des joueurs : DÉSACTIVÉE (le club n'en a pas l'usage). À la première connexion, le mot de
# passe tapé devenait celui du joueur : quiconque connaissait son email pouvait prendre son compte.
# Pour la réactiver un jour : variable d'environnement PLAYER_LOGIN=1.
PLAYER_LOGIN = os.environ.get("PLAYER_LOGIN") == "1"


def _egal(a, b):
    """Comparaison de deux textes en temps constant (ne révèle pas à quelle lettre ça diffère)."""
    return hmac.compare_digest((a or "").encode("utf-8"), (b or "").encode("utf-8"))


def _admin_ok(email, password):
    """Identifiants admin valides. Le mot de passe par défaut « changeme » est refusé en ligne
    (il est public, dans le code) : il ne sert qu'en développement local."""
    if ADMIN_PASSWORD_PAR_DEFAUT and not LOCAL_DEV:
        return False
    return _egal(email, ADMIN_EMAIL.lower()) and _egal(password, ADMIN_PASSWORD)


def _destination_sure(url, defaut):
    """Adresse de retour acceptable après connexion/action : uniquement un chemin du site lui-même.
    Refuse « https://autre-site », « //autre-site », « \\autre-site » (redirection ouverte, utilisée
    pour hameçonner juste après la connexion)."""
    url = (url or "").strip()
    if not url or not url.startswith("/") or url.startswith("//") or "\\" in url:
        return defaut
    p = urlparse(url)
    if p.scheme or p.netloc:
        return defaut
    return url
# Mot de passe donné à un nouvel accès staff « cahier d'entraînement » (ou après une
# réinitialisation) : le compte est obligé d'en choisir un personnel à sa toute première
# connexion suivante, il ne peut rien faire d'autre tant que ce n'est pas fait. Change cette
# valeur dans les variables d'environnement Render si tu veux un autre mot de passe par défaut.
STAFF_DEFAULT_PASSWORD = os.environ.get("STAFF_DEFAULT_PASSWORD", "Bienvenue2026")
# Lien de démo public : quiconque a ce lien voit le site en lecture seule, sans compte,
# avec le mode démo (noms floutés) activé automatiquement. Change cette valeur si tu veux
# un lien différent, et ne le partage qu'avec des prospects (il donne accès en lecture à tout).
DEMO_TOKEN = os.environ.get("DEMO_TOKEN", "decouverte-club1")
# Comptes STAFF (accès lecture seule : navigue partout mais ne voit aucune action de
# modification) : autant de comptes que voulu, chacun avec SON PROPRE email/mot de passe.
# Sur Render, ajoute des variables d'environnement par paire numérotée :
#   STAFF_EMAIL_1 / STAFF_PASSWORD_1
#   STAFF_EMAIL_2 / STAFF_PASSWORD_2
#   STAFF_EMAIL_3 / STAFF_PASSWORD_3
#   ... (jusqu'à 20 comptes staff possibles)
# L'ancienne paire sans numéro (STAFF_EMAIL / STAFF_PASSWORD), si tu l'avais déjà
# configurée, continue aussi de fonctionner comme un compte staff de plus.


def _load_staff_accounts():
    accounts = []
    legacy_email = os.environ.get("STAFF_EMAIL")
    legacy_password = os.environ.get("STAFF_PASSWORD")
    if legacy_email and legacy_password:
        accounts.append((legacy_email.strip().lower(), legacy_password))
    for i in range(1, 21):
        email = os.environ.get(f"STAFF_EMAIL_{i}")
        password = os.environ.get(f"STAFF_PASSWORD_{i}")
        if email and password:
            accounts.append((email.strip().lower(), password))
    return accounts
STAFF_ACCOUNTS = _load_staff_accounts()
# Le site entier est privé : seule une personne connectée (admin OU staff) peut voir
# quoi que ce soit. Seules ces 2 routes restent accessibles sans connexion (sinon
# impossible d'atteindre la page de connexion elle-même).
PUBLIC_ENDPOINTS = {"login", "static", "demo_login", "pwa_manifest", "pwa_service_worker",
                    "robots_txt", "confidentialite", "conditions", "ping", "reveil"}


@app.before_request
def force_https():
    """DÉSACTIVÉ (29/09) : cette redirection maison, censée renvoyer une arrivée en http
    vers https, provoquait en réalité une boucle de redirection infinie empêchant toute
    connexion — très probablement parce que l'en-tête X-Forwarded-Proto que Render (ou un
    proxy intermédiaire) transmet à l'appli ne vaut pas fiablement "https" même pour une
    vraie connexion https du visiteur, ce qui fait que la condition ci-dessous restait
    vraie indéfiniment et que l'appli se redirigeait vers... la même adresse.
    Render impose déjà lui-même le https sur les domaines *.onrender.com (une arrivée en
    http y est automatiquement basculée avant même d'atteindre l'appli) : ce garde-fou
    applicatif était donc redondant, et sa panne bien plus grave que le problème qu'il
    tentait de résoudre (l'obligation occasionnelle de se connecter deux fois). On le
    laisse désactivé tant qu'on n'a pas de moyen fiable de distinguer le vrai schéma
    d'origine ; le HSTS ci-dessous (Strict-Transport-Security) suffit à faire repasser
    en https les navigateurs qui ont déjà visité le site une fois."""
    return
    if LOCAL_DEV:
        return
    if request.headers.get("X-Forwarded-Proto", "https") != "https":
        return redirect(request.url.replace("http://", "https://", 1), code=308)


@app.after_request
def securite_en_tetes(response):
    """Garde-fous standards : pas d'interprétation hasardeuse des types de fichiers, pas
    d'affichage du site dans une iframe d'un autre site, pas de fuite de l'adresse des pages
    internes vers l'extérieur, et rappel au navigateur de ne revenir qu'en HTTPS."""
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    if not LOCAL_DEV:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


_COMPRESSIBLE = ("text/html", "text/css", "text/plain", "text/csv", "application/json", "application/javascript",
                 "text/javascript", "image/svg+xml", "application/xml", "text/xml")
_STATIC_GZ = {}   # (chemin, date de modification, taille) -> contenu compressé : le CSS/JS ne se recompresse pas à chaque visite


@app.after_request
def compresser_reponse(response):
    """Compresse en gzip les pages et fichiers texte (HTML 400 à 700 Ko, CSS 365 Ko) quand le navigateur
    l'accepte : ~5 à 8 fois moins de données à transférer. Ne change aucun chiffre ni aucun contenu."""
    try:
        if (response.status_code != 200 or response.headers.get("Content-Encoding")
                or "gzip" not in (request.headers.get("Accept-Encoding") or "").lower()
                or (response.mimetype or "") not in _COMPRESSIBLE or response.is_streamed and not response.direct_passthrough
                or request.method == "HEAD" or "Content-Range" in response.headers):
            return response
        statique = request.endpoint == "static"
        if response.direct_passthrough:
            if not statique:
                return response
            response.direct_passthrough = False
        data = response.get_data()
        if len(data) < 800:
            return response
        if statique:
            cle = (request.path, response.headers.get("Last-Modified"), len(data))
            blob = _STATIC_GZ.get(cle)
            if blob is None:
                blob = gzip.compress(data, compresslevel=6)
                if len(_STATIC_GZ) < 64:
                    _STATIC_GZ[cle] = blob
        else:
            blob = gzip.compress(data, compresslevel=5)
        if len(blob) >= len(data):
            return response
        response.set_data(blob)
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Content-Length"] = str(len(blob))
        response.headers.add("Vary", "Accept-Encoding")
    except Exception:
        pass
    return response


@app.before_request
def require_login_everywhere():
    if request.endpoint is None or request.endpoint in PUBLIC_ENDPOINTS:
        return
    if not session.get("logged_in"):
        return redirect(url_for("login", next=request.full_path))


@app.before_request
def verifier_origine():
    """Refuse un envoi de formulaire (POST...) venu d'un AUTRE site : sans ça, une page piégée
    pourrait faire exécuter une action (suppression d'un match...) à un administrateur connecté.
    On se fie d'abord à l'en-tête Sec-Fetch-Site (posé par le navigateur, non modifiable par une page),
    sinon à Origin comparé à l'adresse du site. Sans aucun de ces en-têtes, on laisse passer."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    site = (request.headers.get("Sec-Fetch-Site") or "").lower()
    if site:
        if site == "cross-site":
            abort(403)
        return
    origine = request.headers.get("Origin") or request.headers.get("Referer") or ""
    hote = urlparse(origine).netloc.lower() if origine else ""
    if not hote:
        return
    acceptes = {request.host.lower(),
                (request.headers.get("X-Forwarded-Host") or "").split(",")[0].strip().lower()}
    if hote not in acceptes:
        abort(403)


@app.before_request
def gate_demo_access():
    """Le mode démonstration ne donne accès ni aux espaces internes, ni aux actions qui
    modifient de vraies données."""
    # Les espaces Documents / Calendrier contiennent des informations internes au staff :
    # ils restent totalement invisibles pour les visiteurs du lien de démonstration. Le
    # Cahier des charges (dont le P.P.I.D) est, lui, consultable en démo — pour montrer la
    # fonctionnalité — mais uniquement en lecture : toute action qui modifie des données
    # réelles (tâches, documents, évaluations PPID...) reste bloquée, quel que soit le
    # préfixe de la page qui la déclenche.
    demo_blocked_prefixes = ("documents", "calendrier", "ppid_")
    demo_blocked_actions = {
        "cahier_charges_add", "cahier_charges_status", "cahier_charges_delete",
        "cahier_charges_upload", "cahier_charges_add_link", "cahier_charges_doc_delete",
    }
    if session.get("demo_forced") and request.endpoint and (
        request.endpoint.startswith(demo_blocked_prefixes)
        or request.endpoint in demo_blocked_actions
    ):
        flash("Cet espace n'est pas accessible en mode démonstration.", "error")
        return redirect(url_for("landing"))


# Un compte joueur n'a accès qu'à un petit sous-ensemble du site : son espace, le
# calendrier (en lecture seule — les routes qui ajoutent/modifient/suppriment des
# événements ne sont volontairement PAS dans cette liste), les documents qui lui sont
# partagés, et ses propres stats. Liste blanche plutôt que liste noire : plus sûr,
# ça ne dépend pas de penser à bloquer chaque nouvelle page d'analyse à l'avenir.
PLAYER_ALLOWED_ENDPOINTS = {
    "player_home", "logout", "static", "pwa_manifest", "pwa_service_worker", "ping", "reveil",
    "calendrier", "calendrier_api_events",
    "player_documents", "player_document_download", "player_document_preview",
    "player_stats",
    "player_evaluations", "player_ppid_auto_update",
}


# Un accès staff « cahier d'entraînement » ne peut atteindre que cette page et les actions
# qui s'y rattachent (suivi P.P.I.D, tâches, documents du joueur). Tout le reste du site —
# analyse vidéo, effectif, calendrier, administration — lui est fermé.
STAFF_CAHIER_ALLOWED_ENDPOINTS = {
    "cahier_charges", "cahier_charges_add", "cahier_charges_status", "cahier_charges_delete",
    "cahier_player_add",
    "cahier_charges_upload", "cahier_charges_add_link", "cahier_charges_doc_delete",
    "ppid_rugby_add", "ppid_rugby_edit", "ppid_rugby_delete",
    "ppid_physical_add", "ppid_physical_edit", "ppid_physical_delete",
    "ppid_entretien_add", "ppid_entretien_edit", "ppid_entretien_delete",
    "documents_download", "documents_preview",
    "staff_changer_mdp",
    "logout", "login", "static", "pwa_manifest", "pwa_service_worker",
    "robots_txt", "confidentialite", "conditions", "ping", "reveil",
}
# Endpoints restant joignables même quand un mot de passe personnel doit encore être choisi
# (sinon impossible d'atteindre la page qui permet justement de le choisir, ou de se déconnecter).
STAFF_CHANGER_MDP_ENDPOINTS = {
    "staff_changer_mdp", "logout", "static", "pwa_manifest", "pwa_service_worker", "ping", "reveil",
}


# Portée d'un accès staff créé depuis le site : « complet » = voit tout le site (analyse vidéo, stats, effectif,
# calendrier, documents, cahier) sans les actions réservées à l'admin ; « cahier » = cahier d'entraînement seul.
STAFF_SCOPES = {"complet": "Tout le site", "cahier": "Cahier d'entraînement seul"}


# Le cahier d'entraînement n'est plus utilisé sur ce site (il vit désormais sur UBB Prism) : toutes ses pages,
# actions, exports et imports répondent par un simple message, pour tout le monde (admin compris).
# Les données restent intactes en base ; pour le rouvrir un jour, mettre CAHIER_FERME = False.
CAHIER_FERME = True
CAHIER_ENDPOINTS_FERMES = {"export_ppid", "import_ppid"}


@app.before_request
def cahier_ferme():
    ep = request.endpoint or ""
    if CAHIER_FERME and (ep.startswith("cahier_") or ep in CAHIER_ENDPOINTS_FERMES):
        return render_template("cahier_ferme.html"), 200


# Documents, Calendrier et Entraînement retirés du site : plus aucun accès (404), données laissées en base.
SECTIONS_RETIREES = True


@app.before_request
def sections_retirees():
    ep = request.endpoint or ""
    if SECTIONS_RETIREES and (ep.startswith(("documents", "calendrier")) or ep in ("season_entrainement", "delete_training_session")):
        abort(404)


@app.before_request
def gate_staff_cahier():
    if session.get("staff_scope") not in STAFF_SCOPES or not request.endpoint:
        return
    if session.get("staff_must_change_password") and request.endpoint not in STAFF_CHANGER_MDP_ENDPOINTS:
        return redirect(url_for("staff_changer_mdp"))
    if session.get("staff_scope") != "cahier" or request.endpoint in STAFF_CAHIER_ALLOWED_ENDPOINTS:
        return
    return redirect(url_for("cahier_charges"))


@app.before_request
def fermer_sessions_joueur():
    """Connexion joueur désactivée : une session joueur encore ouverte (cookie d'un an) est fermée."""
    if session.get("is_player") and not PLAYER_LOGIN and request.endpoint not in ("login", "logout", "static"):
        session.clear()
        return redirect(url_for("login"))


@app.before_request
def gate_player_access():
    if session.get("is_player") and request.endpoint and request.endpoint not in PLAYER_ALLOWED_ENDPOINTS:
        flash("Cette page n'est pas accessible depuis un compte joueur.", "error")
        return redirect(url_for("player_home"))


def admin_required(view):
    """Garde-fou pour les actions réservées à l'admin (import, suppression, validation
    composition, sauvegarde...). Le staff est bien connecté (passe le before_request
    global) mais n'a pas le droit d'exécuter ces actions."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("is_admin"):
            flash("Action réservée à l'administrateur.", "error")
            return redirect(url_for("landing"))
        return view(*args, **kwargs)
    return wrapped


# ───────────── Sauvegardes automatiques ─────────────
BACKUP_KEEP = 12
BACKUP_AUTO_DAYS = 7
BACKUP_DOWNLOAD_ALERT_DAYS = 7


def _kv_get(db, key):
    r = db.execute("SELECT value FROM app_kv WHERE key = %s", (key,)).fetchone()
    return r["value"] if r else None


def _kv_set(db, key, value):
    db.execute("INSERT INTO app_kv (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
               (key, value))


COMPO_PREVUE_KEY = "compo_prevue"


def _compo_prevue_get(db):
    try:
        d = json.loads(_kv_get(db, COMPO_PREVUE_KEY) or "{}")
    except ValueError:
        d = {}
    slots = (d.get("slots") or [])[:23]
    d["slots"] = slots + [""] * (23 - len(slots))
    d.setdefault("stats", {})
    d.setdefault("adversaire", "")
    return d


def _apply_compo_prevue(db, match_id):
    """À l'import d'un XML : si une composition a été préparée à l'avance, elle est posée sur le
    nouveau match (minutes à 0 : elles restent « à compléter »), puis la réserve est vidée."""
    d = _compo_prevue_get(db)
    if not any(d["slots"]):
        return False
    stats = {}
    for name in d["slots"]:
        if not name:
            continue
        s = {"minutes": 0, "yellow": 0, "red": 0}
        poste = (d["stats"].get(name) or {}).get("poste")
        if poste in STATS_POSTES:
            s["poste"] = poste
        stats[name] = s
    db.execute("UPDATE matches SET composition_json = %s, player_match_stats_json = %s WHERE id = %s",
               (json.dumps(d["slots"]), json.dumps(stats), match_id))
    db.execute("DELETE FROM app_kv WHERE key = %s", (COMPO_PREVUE_KEY,))
    db.commit()
    return True


def make_snapshot(kind):
    """Instantané compressé de tous les matchs (même format que « Sauvegarder les données »,
    donc restaurable avec « Restaurer une sauvegarde »). Ne doit jamais bloquer l'action en cours."""
    try:
        db = get_db()
        rows = [dict(r) for r in db.execute("SELECT * FROM matches ORDER BY id").fetchall()]
        if not rows:
            return False
        blob = gzip.compress(json.dumps(rows, ensure_ascii=False).encode("utf-8"))
        db.execute("INSERT INTO app_backups (created_at, kind, n_matches, data) VALUES (%s, %s, %s, %s)",
                   (datetime.utcnow().isoformat(timespec="seconds"), kind, len(rows), blob))
        db.execute("DELETE FROM app_backups WHERE id NOT IN (SELECT id FROM app_backups ORDER BY id DESC LIMIT %s)",
                   (BACKUP_KEEP,))
        db.commit()
        return True
    except Exception:
        try:
            get_db().rollback()
        except Exception:
            pass
        return False


def _days_since(iso):
    try:
        return (datetime.utcnow() - datetime.fromisoformat(iso)).days
    except Exception:
        return None


def backup_status():
    """État des sauvegardes pour l'admin ; fait au passage l'instantané hebdomadaire si besoin."""
    db = get_db()
    last = db.execute("SELECT created_at FROM app_backups ORDER BY id DESC LIMIT 1").fetchone()
    if (last is None or (_days_since(last["created_at"]) or 0) >= BACKUP_AUTO_DAYS) and make_snapshot("auto"):
        last = db.execute("SELECT created_at FROM app_backups ORDER BY id DESC LIMIT 1").fetchone()
    dl = _kv_get(db, "last_download")
    dl_days = _days_since(dl) if dl else None
    n_matches = db.execute("SELECT COUNT(*) AS n FROM matches").fetchone()["n"]
    return {"last_auto": last["created_at"] if last else None,
            "download_days": dl_days, "never_downloaded": dl is None,
            "alert": n_matches > 0 and (dl is None or (dl_days or 0) >= BACKUP_DOWNLOAD_ALERT_DAYS)}


def match_todo(match):
    """Ce qu'il reste à compléter sur un match (composition, minutes, score, touches, Surfeurs,
    origines Zone Gold). Chaque ligne : {label, ok, detail, url}. Jamais bloquant."""
    mid = match["id"]
    manual = match.get("manual_stats") or {}
    comp = [c for c in (match.get("composition") or []) if c]
    stats = match.get("player_match_stats") or {}
    items = []

    def add(label, ok, detail, endpoint, anchor=""):
        items.append({"label": label, "ok": bool(ok), "detail": detail, "url": url_for(endpoint, match_id=mid) + anchor})

    add("Composition", bool(comp), "" if comp else "non saisie", "match_composition")
    # Seuls les titulaires (cases 1 à 15) doivent avoir des minutes : un remplaçant sans minutes
    # est un joueur qui n'est pas entré en jeu, ce n'est pas une saisie oubliée.
    brut = list(match.get("composition") or [])
    sans = [c for i, c in enumerate(brut) if c and i < 15 and not (stats.get(c) or {}).get("minutes")]
    add("Minutes jouées", bool(comp) and not sans,
        "" if not sans else (f"{len(sans)} joueur(s) sans minutes — leurs notes manquent" if comp else "après la composition"),
        "match_composition")
    try:
        score_ok = bool(_resolve_match_score(match)[2])   # saisi à la main OU reconstruit depuis le XML
    except Exception:
        score_ok = True
    add("Score du match", score_ok, "" if score_ok else "à saisir (le XML ne donne pas le score complet)", "match_detail")
    add("Lancements des touches", bool(manual.get("touches")), "" if manual.get("touches") else "non renseignés", "match_touches")
    try:
        surf = bool(_surfeurs_touches(manual))
    except Exception:
        surf = True
    add("Surfeurs", surf, "" if surf else "aucune touche placée", "match_surfeurs")
    try:
        z = compute_zone_gold_log(match["instances"], overrides=manual.get("zone_gold"))
        manque = sum(1 for side in ("own", "adverse") for r in (z.get(side) or {}).get("rows", []) if not r.get("origine"))
    except Exception:
        manque = 0
    add("Origines Zone Gold", manque == 0, "" if manque == 0 else f"{manque} entrée(s) sans origine", "match_zone_gold")
    return items


def match_parts(m):
    """(journée, équipe citée en premier, seconde équipe, à l'extérieur ?) — l'adversaire passe devant à l'extérieur."""
    g = (lambda k: (m[k] if k in m.keys() else None)) if not isinstance(m, dict) else m.get
    own, opp = g("own_team") or g("own_team_tag") or "", g("opponent") or "?"
    ext = (g("venue") or "").strip().lower().startswith("ext")
    a, b = (opp, own) if ext else (own, opp)
    return (g("journee") or "").strip(), a, b, ext


def match_title(m):
    """Titre d'un match : « J5 · Équipe vs Adversaire » ; à l'extérieur l'adversaire est cité en premier."""
    j, a, b, _ = match_parts(m)
    return (f"{j} · " if j else "") + f"{a} vs {b}".strip()


def _match_nav_options():
    """Liste déroulante de la barre du haut : tous les matchs (du plus ancien au plus récent), chacun
    avec le lien vers la MÊME page pour ce match, pour passer d'un match à l'autre sans repasser par l'accueil."""
    try:
        rows = get_db().execute("SELECT id, own_team, opponent, match_date, venue, journee FROM matches "
                                "ORDER BY COALESCE(match_date, created_at), id").fetchall()
    except Exception:
        return []
    endpoint, args = request.endpoint, dict(request.view_args or {})
    out = []
    for r in rows:
        try:
            url = url_for(endpoint, **{**args, "match_id": r["id"]})
        except Exception:
            url = url_for("match_detail", match_id=r["id"])
        label = match_title(r) + (f" · {r['match_date']}" if r["match_date"] else "")
        out.append({"id": r["id"], "label": label, "url": url})
    return out


def _slide_tag(match, avec_score=True):
    """Texte de la ligne commune en haut des diapos : « UBB vs ÉCOSSE · J5 · 21/09/2026 » (sans le score : il figure sur Review et sur la couverture). avec_score=False : journée et date seulement."""
    try:
        key = ("_slide_tag", match["id"], avec_score)
        if key in g.__dict__:
            return g.__dict__[key]
        own_team = match["own_team"] or ""
        abbr = "UBB" if "bordeaux" in own_team.lower() else own_team[:3].upper()
        parts = [f"{abbr} vs {(match['opponent'] or '').upper()}"] if avec_score else []
        journee = (match.get("journee") or "").strip()
        if journee:
            parts.append(journee)
        d = match.get("match_date")
        if d:
            s = d.strftime("%d/%m/%Y") if hasattr(d, "strftime") else str(d)[:10]
            if len(s) == 10 and s[4] == "-":
                s = f"{s[8:10]}/{s[5:7]}/{s[0:4]}"
            parts.append(s)
        g.__dict__[key] = " · ".join(parts)
        return g.__dict__[key]
    except Exception:
        return ""


@app.context_processor
def inject_logged_in():
    ctx = {
        "logged_in": session.get("logged_in", False), "is_admin": session.get("is_admin", False),
        "is_player": session.get("is_player", False),
        # Accès staff limité au cahier d'entraînement : la navigation se réduit à cette page.
        "is_staff_cahier": session.get("staff_scope") == "cahier",
        "demo_forced": session.get("demo_forced", False),
        "user_email": session.get("user_email", ""),
        "club_name": CLUB_NAME, "club_full_name": CLUB_FULL_NAME,
        "asset_version": ASSET_VERSION,
        "match_nav_options": _match_nav_options, "slide_tag": _slide_tag, "match_title": match_title, "match_parts": match_parts, "backup_status": backup_status, "match_todo": match_todo,
    }
    # Liste légère (id + nom) de tous les joueurs, pour la recherche rapide dans la barre
    # du haut (voir _match_subnav.html) — disponible sur toutes les pages plutôt que la
    # seule page Cahier d'entraînement. Calculée seulement quand elle a un sens : connecté,
    # pas un compte joueur, pas en mode démo (noms flous), et pas un accès staff limité
    # (menu déjà réduit à une seule page pour ces comptes-là).
    if ctx["logged_in"] and not ctx["is_player"] and not ctx["demo_forced"] and not ctx["is_staff_cahier"]:
        try:
            ctx["nav_players"] = get_db().execute(
                "SELECT id, first_name, last_name FROM players ORDER BY last_name, first_name"
            ).fetchall()
        except Exception:
            ctx["nav_players"] = []
    else:
        ctx["nav_players"] = []
    return ctx

# Contenu du service worker, généré en Python pour pouvoir y injecter ASSET_VERSION :
# le nom du cache change donc à chaque redémarrage/déploiement, ce qui vide
# automatiquement l'ancien cache (voir le handler "activate" ci-dessous) sans
# jamais servir une vieille version du CSS/JS aux téléphones qui ont installé
# l'appli.
SERVICE_WORKER_JS = """
const CACHE_NAME = "rugby-analytics-shell-%(v)s";
const APP_SHELL = [
  "/static/style.css",
  "/static/demo-mode.js",
  "/static/sortable.js",
  "/static/calendar.js",
  "/static/logo.png",
  "/static/icon-192.png",
  "/static/icon-512.png",
];
// Écran d'attente gardé en cache : c'est lui qui s'affiche tout de suite quand le
// serveur, mis en veille par l'hébergeur, met une trentaine de secondes à repartir.
const PAGE_REVEIL = "/reveil";
// ms sans réponse avant d'afficher l'écran d'attente. Volontairement généreux (un vrai
// redémarrage à froid prend 30-40s, largement au-dessus) : une valeur trop basse
// déclenche l'écran d'attente pour une page simplement un peu lente (grosse saison,
// serveur gratuit peu puissant) et pas seulement pour un serveur endormi.
const DELAI_AVANT_REVEIL = 8000;

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => cache.addAll(APP_SHELL.concat([PAGE_REVEIL])))
      .catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return; // jamais les POST (uploads, ajouts de docs/événements...)
  const url = new URL(req.url);

  // Fichiers de l'appli (CSS/JS/icônes) : servis depuis le cache pour un chargement
  // instantané, et rafraîchis en arrière-plan dès que le réseau répond.
  if (url.origin === self.location.origin && APP_SHELL.includes(url.pathname)) {
    event.respondWith(
      caches.match(req).then((cached) => {
        const network = fetch(req)
          .then((res) => {
            caches.open(CACHE_NAME).then((cache) => cache.put(req, res.clone()));
            return res;
          })
          .catch(() => cached);
        return cached || network;
      })
    );
    return;
  }

  // Le test de réveil ne passe jamais par le cache : il doit refléter l'état réel
  // du serveur.
  if (url.origin === self.location.origin && url.pathname === "/ping") return;

  // Marqueur posé par reveil.html après être déjà passé une fois par l'écran d'attente
  // pour cette navigation (voir reussi() dans reveil.html) : on laisse alors le
  // navigateur gérer la requête normalement, sans réappliquer le délai-couperet
  // ci-dessous. Sans ça, une page qui reste plus lente que DELAI_AVANT_REVEIL même une
  // fois le serveur bien réveillé (grosse saison, machine gratuite lente) redéclenche
  // l'écran d'attente à chaque tentative et boucle indéfiniment sans jamais s'afficher.
  if (url.origin === self.location.origin && url.searchParams.has("sw_bypass")) return;

  // Ouverture d'une page : réseau d'abord, mais si rien ne répond au bout de
  // quelques secondes (serveur en train de redémarrer), on affiche l'écran
  // d'attente en cache. La requête réseau, elle, continue en arrière-plan et
  // finit de réveiller le serveur.
  if (req.mode === "navigate") {
    event.respondWith(
      new Promise((resolve) => {
        let repondu = false;
        const minuteur = setTimeout(() => {
          if (repondu) return;
          caches.match(PAGE_REVEIL).then((attente) => {
            if (repondu) return;
            if (attente) { repondu = true; resolve(attente); }
          });
        }, DELAI_AVANT_REVEIL);

        fetch(req).then(
          (res) => { repondu = true; clearTimeout(minuteur); resolve(res); },
          () => {
            clearTimeout(minuteur);
            if (repondu) return;
            caches.match(req).then((cache) => {
              if (repondu) return;
              repondu = true;
              if (cache) { resolve(cache); return; }
              caches.match(PAGE_REVEIL).then((attente) => resolve(attente || Response.error()));
            });
          }
        );
      })
    );
    return;
  }

  // Autres requêtes (données, images...) : réseau d'abord, cache en filet de sécurité.
  event.respondWith(fetch(req).catch(() => caches.match(req)));
});
""" % {"v": ASSET_VERSION}

# ---------------------------------------------------------------------------
# PWA — rend le site installable sur l'écran d'accueil (iPhone/Android), sans
# passer par l'App Store/Play Store. Manifest généré dynamiquement (pas un
# fichier static) pour reprendre le nom du club configuré par CLUB_NAME /
# CLUB_FULL_NAME. Les deux routes doivent rester accessibles sans connexion
# (voir PUBLIC_ENDPOINTS) : le navigateur les demande dès la page de login,
# avant que la personne ne soit authentifiée.
# ---------------------------------------------------------------------------


@app.route("/manifest.json")
def pwa_manifest():
    manifest = {
        "name": f"{CLUB_FULL_NAME} — Rugby Analytics",
        "short_name": CLUB_NAME or "Rugby Analytics",
        "description": "Analyse vidéo, documents, calendrier et suivi du staff, au même endroit.",
        "start_url": "/?source=pwa",
        "scope": "/",
        "display": "standalone",
        "orientation": "portrait-primary",
        "background_color": "#10181f",
        "theme_color": "#530d34",
        "icons": [
            {"src": url_for("static", filename="icon-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": url_for("static", filename="icon-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": url_for("static", filename="icon-maskable-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    # mimetype précis (et pas juste application/json) : certains navigateurs sont
    # stricts sur ce point pour proposer l'installation de l'appli.
    return Response(json.dumps(manifest, ensure_ascii=False), mimetype="application/manifest+json")


@app.route("/sw.js")
def pwa_service_worker():
    resp = Response(SERVICE_WORKER_JS, mimetype="application/javascript")
    # Le fichier de service worker ne doit jamais rester en cache navigateur :
    # sinon une mise à jour du site ne serait jamais détectée par les téléphones
    # qui ont déjà installé l'appli.
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/ping")
def ping():
    """Réponse la plus légère possible, sans toucher à la base : sert à savoir si le
    serveur est réveillé (page /reveil) et à le maintenir éveillé depuis un service
    de ping externe."""
    resp = Response("ok", mimetype="text/plain")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/reveil")
def reveil():
    """Écran d'attente affiché pendant le redémarrage du serveur. Il est mis en cache
    par le navigateur (voir le service worker) : c'est ce qui permet de l'afficher
    instantanément alors même que le serveur, lui, ne répond pas encore."""
    return render_template("reveil.html")


@app.route("/robots.txt")
def robots_txt():
    """Le site est privé (données de joueurs) : on demande explicitement aux moteurs de
    recherche de ne rien indexer. Pas de sitemap, il n'y a aucune page publique à référencer."""
    return Response("User-agent: *\nDisallow: /\n", mimetype="text/plain")


@app.route("/confidentialite")
def confidentialite():
    return render_template("confidentialite.html")


@app.route("/conditions")
def conditions():
    return render_template("conditions.html")


@app.errorhandler(404)
def page_introuvable(error):
    return render_template("erreur.html", code=404,
                           titre="Page introuvable",
                           message="Cette adresse ne correspond à aucune page du site. "
                                   "Le lien est peut-être ancien, ou le match a été supprimé."), 404


@app.errorhandler(500)
def erreur_serveur(error):
    message = ("Le site n'a pas réussi à afficher cette page. "
               "Réessaie dans un instant ; si ça se reproduit, signale-le.")
    exc = getattr(error, "original_exception", None) or error
    try:
        import traceback
        tb = traceback.extract_tb(exc.__traceback__)
        app.logger.error("Erreur 500 sur %s : %r", request.path, exc, exc_info=exc)
        if session.get("is_admin"):
            # Aide au diagnostic : seul un administrateur connecté voit la cause technique.
            fin = tb[-1] if tb else None
            message += f" [Détail admin : {type(exc).__name__}: {str(exc)[:300]}" + (f" — {fin.filename.split('/')[-1]}:{fin.lineno} dans {fin.name}" if fin else "") + "]"
    except Exception:
        pass
    return render_template("erreur.html", code=500, titre="Une erreur est survenue", message=message), 500


@app.errorhandler(413)
def fichier_trop_gros(error):
    return render_template("erreur.html", code=413,
                           titre="Fichier trop volumineux",
                           message="Ce fichier dépasse la taille maximale acceptée (30 Mo). "
                                   "Compresse-le ou dépose-le sous forme de lien."), 413


@app.route("/demo/<token>")
def demo_login(token):
    if token != DEMO_TOKEN:
        flash("Lien de démonstration invalide.", "error")
        return redirect(url_for("login"))
    session.permanent = True
    session["logged_in"] = True
    session["is_admin"] = False
    session["demo_forced"] = True
    session["user_email"] = "démo"
    return redirect(url_for("landing", demo="1"))


# Anti-force brute : au-delà de 8 essais ratés en 10 minutes depuis la même adresse IP,
# la page de connexion refuse d'examiner le mot de passe pendant le reste du créneau. Le
# compteur vit en mémoire (remis à zéro au redémarrage) : c'est suffisant pour décourager
# un robot, sans base de données ni dépendance supplémentaire.
LOGIN_MAX_ESSAIS = 8
LOGIN_FENETRE = timedelta(minutes=10)
_essais_connexion = {}


def _ip_client():
    """Adresse du visiteur. On prend la DERNIÈRE entrée de X-Forwarded-For (celle qu'ajoute le
    serveur de Render) : la première est écrite par le visiteur lui-même, il pouvait donc la
    changer à chaque essai pour contourner la limite de tentatives."""
    xff = request.headers.get("X-Forwarded-For", "")
    derniere = xff.split(",")[-1].strip() if xff else ""
    return derniere or request.remote_addr or "?"


def _cles_connexion(ip, email=""):
    """Un essai compte contre l'adresse ET contre l'email visé : changer d'adresse ne suffit plus
    à enchaîner les mots de passe sur un même compte."""
    cles = [ip]
    if email:
        cles.append("mail:" + email[:200])
    return cles


def _connexion_bloquee(ip, email=""):
    bloque = False
    for cle in _cles_connexion(ip, email):
        essais = [t for t in _essais_connexion.get(cle, []) if datetime.utcnow() - t < LOGIN_FENETRE]
        _essais_connexion[cle] = essais
        bloque = bloque or len(essais) >= LOGIN_MAX_ESSAIS
    if len(_essais_connexion) > 5000:   # le dictionnaire ne doit pas grossir sans limite
        for cle in [c for c, v in _essais_connexion.items() if not v][:2500]:
            _essais_connexion.pop(cle, None)
    return bloque


def _connexion_ratee(ip, email=""):
    for cle in _cles_connexion(ip, email):
        _essais_connexion.setdefault(cle, []).append(datetime.utcnow())


def _connexion_reussie(ip, email=""):
    for cle in _cles_connexion(ip, email):
        _essais_connexion.pop(cle, None)


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = _destination_sure(request.values.get("next"), url_for("landing"))
    ip = _ip_client()
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if _connexion_bloquee(ip, email):
            flash("Trop de tentatives de connexion. Réessaie dans quelques minutes.", "error")
            return render_template("login.html", next_url=next_url)
        password = request.form.get("password", "")
        next_target = _destination_sure(request.form.get("next"), url_for("landing"))
        if _admin_ok(email, password):
            session.permanent = True
            session["logged_in"] = True
            session["is_admin"] = True
            session["is_player"] = False
            session["demo_forced"] = False
            session["user_email"] = email
            _connexion_reussie(ip, email)
            flash("Connecté.", "success")
            return redirect(next_target)
        for staff_email, staff_password in STAFF_ACCOUNTS:
            if _egal(email, staff_email) and _egal(password, staff_password):
                session.permanent = True
                session["logged_in"] = True
                session["is_admin"] = False
                session["is_player"] = False
                session["demo_forced"] = False
                session["user_email"] = email
                _connexion_reussie(ip, email)
                flash("Connecté.", "success")
                return redirect(next_target)
        db = get_db()
        staff = db.execute(
            "SELECT * FROM staff_accounts WHERE email = %s", (email,)
        ).fetchone()
        if staff:
            if check_password_hash(staff["password_hash"], password):
                session.permanent = True
                session["logged_in"] = True
                session["is_admin"] = False
                session["is_player"] = False
                session["demo_forced"] = False
                session["staff_scope"] = staff["scope"]
                session["staff_must_change_password"] = bool(staff["must_change_password"])
                session["user_email"] = email
                _connexion_reussie(ip, email)
                if staff["must_change_password"]:
                    flash(f"Bienvenue {staff['first_name']} ! Choisis ton propre mot de passe avant de continuer.", "success")
                    return redirect(url_for("staff_changer_mdp"))
                flash("Connecté.", "success")
                if staff["scope"] == "cahier":
                    return redirect(url_for("cahier_charges"))
                return redirect(next_target)
            _connexion_ratee(ip, email)
            flash("Email ou mot de passe incorrect.", "error")
            return render_template("login.html", next_url=next_url)

        # Comptes joueurs : pas de mot de passe défini au départ. À la toute première
        # connexion, ce que le joueur tape dans le champ mot de passe DEVIENT son mot de
        # passe (pas d'email de confirmation possible sans serveur mail configuré) — voir
        # le message d'aide sur la page de connexion.
        db = get_db()
        player = db.execute("SELECT * FROM players WHERE email = %s", (email,)).fetchone() if PLAYER_LOGIN else None
        if player:
            if not password:
                flash("Merci d'indiquer un mot de passe.", "error")
                return render_template("login.html", next_url=next_url)
            if not player["password_hash"]:
                db.execute(
                    "UPDATE players SET password_hash = %s WHERE id = %s",
                    (generate_password_hash(password), player["id"]),
                )
                db.commit()
                session.permanent = True
                session["logged_in"] = True
                session["is_admin"] = False
                session["is_player"] = True
                session["player_id"] = player["id"]
                session["demo_forced"] = False
                session["user_email"] = email
                _connexion_reussie(ip, email)
                flash(f"Bienvenue {player['first_name']} ! Ton mot de passe vient d'être défini — ressers-t'en pour te reconnecter la prochaine fois.", "success")
                return redirect(url_for("player_home"))
            if check_password_hash(player["password_hash"], password):
                session.permanent = True
                session["logged_in"] = True
                session["is_admin"] = False
                session["is_player"] = True
                session["player_id"] = player["id"]
                session["demo_forced"] = False
                session["user_email"] = email
                _connexion_reussie(ip, email)
                flash("Connecté.", "success")
                return redirect(url_for("player_home") if next_target == url_for("landing") else next_target)
            _connexion_ratee(ip, email)
            flash("Email ou mot de passe incorrect.", "error")
            return render_template("login.html", next_url=next_url)
        _connexion_ratee(ip, email)
        flash("Email ou mot de passe incorrect.", "error")
    return render_template("login.html", next_url=next_url)


@app.route("/logout")
def logout():
    session.pop("logged_in", None)
    session.pop("is_admin", None)
    session.pop("is_player", None)
    session.pop("player_id", None)
    session.pop("demo_forced", None)
    session.pop("staff_scope", None)
    session.pop("staff_must_change_password", None)
    session.pop("user_email", None)
    flash("Déconnecté.", "success")
    return redirect(url_for("login"))


class DB:
    """Petit adaptateur autour de psycopg2 pour garder l'écriture
    db.execute(sql, params).fetchall() / .fetchone() utilisée partout dans ce fichier,
    exactement comme avec sqlite3 avant. Les lignes se comportent comme des dictionnaires
    (row["colonne"]) grâce à RealDictCursor."""
    def __init__(self, conn):
        self._conn = conn
    def execute(self, query, params=()):
        cur = self._conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(query, params)
        return cur
    def commit(self):
        self._conn.commit()
    def close(self):
        self._conn.close()


def _connect():
    if not DATABASE_URL:
        raise RuntimeError(
            "DATABASE_URL n'est pas configurée. Ajoute-la dans les variables "
            "d'environnement Render (elle vient de ta base Neon)."
        )
    return psycopg2.connect(DATABASE_URL)


def get_db():
    if "db" not in g:
        g.db = DB(_connect())
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    conn = _connect()
    db = DB(conn)
    db.execute("""
        CREATE TABLE IF NOT EXISTS matches (
            id SERIAL PRIMARY KEY,
            created_at TEXT NOT NULL,
            match_date TEXT,
            own_team TEXT,
            opponent TEXT NOT NULL,
            competition TEXT,
            venue TEXT,
            own_team_tag TEXT,
            filename TEXT,
            total_instances INTEGER,
            stats_json TEXT,
            players_json TEXT,
            zones_json TEXT,
            instances_json TEXT
        )
    """)
    # Ajout de la colonne si la base existe déjà sans (anciennes versions du site)
    cur = db.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'matches'"
    )
    cols = [r["column_name"] for r in cur.fetchall()]
    if "instances_json" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN instances_json TEXT")
    if "journee" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN journee TEXT")
    if "manual_stats_json" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN manual_stats_json TEXT")
    if "composition_json" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN composition_json TEXT")
    if "row_order_json" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN row_order_json TEXT")
    if "player_match_stats_json" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN player_match_stats_json TEXT")
    if "ubb_overview_json" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN ubb_overview_json TEXT")
    if "score_own" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN score_own INTEGER")
    if "score_opp" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN score_opp INTEGER")
    if "score_ht" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN score_ht TEXT")
    if "match_type" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN match_type TEXT DEFAULT 'championnat'")
    if "hudl_url" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN hudl_url TEXT")
    if "hudl_offset" not in cols:
        db.execute("ALTER TABLE matches ADD COLUMN hudl_offset INTEGER DEFAULT 0")
    db.execute("""
        CREATE TABLE IF NOT EXISTS training_sessions (
            id SERIAL PRIMARY KEY,
            created_at TEXT NOT NULL,
            session_date TEXT,
            items_json TEXT
        )
    """)
    # Comptes joueurs : espace limité (planning en lecture seule, documents qui leur sont
    # partagés, leurs propres stats). Groupes (Avants/Trois-quarts...) génériques et gérables
    # par l'admin, utilisés à la fois pour classer les joueurs et pour cibler le partage
    # de documents.
    db.execute("""
        CREATE TABLE IF NOT EXISTS player_groups (
            id SERIAL PRIMARY KEY,
            name TEXT UNIQUE NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS staff_accounts (
            id SERIAL PRIMARY KEY,
            first_name TEXT NOT NULL,
            last_name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT 'cahier',
            created_by TEXT,
            created_at TEXT NOT NULL,
            must_change_password BOOLEAN NOT NULL DEFAULT TRUE
        )
    """)
    db.execute("ALTER TABLE staff_accounts ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT TRUE")
    db.execute("""
        CREATE TABLE IF NOT EXISTS players (
            id SERIAL PRIMARY KEY,
            first_name TEXT NOT NULL,
            last_name TEXT NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT,
            group_id INTEGER REFERENCES player_groups(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL
        )
    """)
    # Espace Documents du staff : dossiers libres + fichiers stockés DANS la base
    # PostgreSQL (colonne BYTEA) pour survivre aux redéploiements Render (le disque
    # du plan gratuit n'est pas persistant). Les vidéos lourdes passent par des
    # liens (kind='link') plutôt que des fichiers.
    db.execute("""
        CREATE TABLE IF NOT EXISTS doc_folders (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            parent_id INTEGER REFERENCES doc_folders(id) ON DELETE CASCADE,
            created_by TEXT,
            created_at TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS documents (
            id SERIAL PRIMARY KEY,
            folder_id INTEGER REFERENCES doc_folders(id) ON DELETE CASCADE,
            kind TEXT NOT NULL DEFAULT 'file',
            filename TEXT,
            mimetype TEXT,
            size_bytes INTEGER,
            data BYTEA,
            url TEXT,
            title TEXT,
            uploaded_by TEXT,
            uploaded_at TEXT NOT NULL
        )
    """)
    # Partage des documents avec les joueurs : ajouté après coup avec ALTER (la table
    # documents existe déjà en prod) plutôt que dans le CREATE TABLE ci-dessus.
    # visibility : 'staff' (comportement historique, réservé au staff) | 'players'
    # (tous les joueurs) | 'group' (un groupe précis) | 'player' (un joueur précis).
    db.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS visibility TEXT NOT NULL DEFAULT 'staff'")
    db.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS shared_group_id INTEGER REFERENCES player_groups(id) ON DELETE SET NULL")
    db.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS shared_player_id INTEGER REFERENCES players(id) ON DELETE SET NULL")
    # Images déposées depuis le site (blasons des clubs, fond de la page Review).
    # Stockées en base comme les documents, et non dans static/ : le disque de Render
    # est remis à zéro à chaque déploiement, les fichiers y seraient perdus.
    # Clés utilisées : "club-<nom du club slugifié>" pour un blason — déposé une fois,
    # il ressert pour tous les matchs contre cet adversaire — et "review-bg" pour le
    # fond de la page Review.
    db.execute("""
        CREATE TABLE IF NOT EXISTS site_images (
            image_key TEXT PRIMARY KEY,
            label TEXT,
            filename TEXT,
            mimetype TEXT,
            data BYTEA NOT NULL,
            uploaded_by TEXT,
            uploaded_at TEXT NOT NULL
        )
    """)
    # Calendrier du staff : événements divers (réunions, déplacements, rendez-vous...),
    # distincts des matchs/entraînements qui restent gérés ailleurs sur le site.
    db.execute("""
        CREATE TABLE IF NOT EXISTS calendar_events (
            id SERIAL PRIMARY KEY,
            title TEXT NOT NULL,
            description TEXT,
            event_date TEXT NOT NULL,
            event_time TEXT,
            created_by TEXT,
            created_at TEXT NOT NULL
        )
    """)
    # Cahier des charges : suivi de tâches/exigences du staff, à 3 statuts.
    db.execute("""
        CREATE TABLE IF NOT EXISTS charges_items (
            id SERIAL PRIMARY KEY,
            title TEXT NOT NULL,
            description TEXT,
            status TEXT NOT NULL DEFAULT 'a_faire',
            created_by TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """)
    # Onglet par joueur dans le cahier des charges : NULL = tâche générale (comportement
    # historique) ; renseigné = suivi individuel propre à ce joueur (visible staff
    # uniquement, jamais montré au joueur — voir cahier_charges()).
    db.execute("ALTER TABLE charges_items ADD COLUMN IF NOT EXISTS player_id INTEGER REFERENCES players(id) ON DELETE CASCADE")
    # P.P.I.D (Projet Personnalisé Individuel du joueur) : reprise numérique du cahier
    # d'entraînement papier du club (mêmes 3 briques : profil par poste, évaluation rugby,
    # évaluation physique). ppid_position est plus fin que group_id (Avants/Trois-quarts) —
    # ex. "3LC" vs "3LA" — et sert uniquement à mettre en évidence la bonne colonne du
    # tableau de référence "Profil par poste" ; renseigné à la main par l'admin.
    db.execute("ALTER TABLE players ADD COLUMN IF NOT EXISTS ppid_position TEXT")
    # Poste « stats » d'un joueur du XML (réglé dans Administration → Postes des joueurs) :
    # sert aux joueurs absents du cahier ; code_key = code Sportscode en minuscules.
    db.execute("""
        CREATE TABLE IF NOT EXISTS stats_player_postes (
            code_key TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            poste TEXT NOT NULL
        )
    """)
    # Objectifs du club pour la page Saison → Gagner / Perdre (clé du critère -> valeur cible).
    db.execute("""
        CREATE TABLE IF NOT EXISTS gp_cibles (
            critere TEXT PRIMARY KEY,
            valeur DOUBLE PRECISION NOT NULL
        )
    """)
    # Plan de formation au poste (contenu JSON modifiable depuis la page).
    db.execute("""
        CREATE TABLE IF NOT EXISTS plans_formation (
            slug TEXT PRIMARY KEY,
            nom TEXT NOT NULL,
            data TEXT NOT NULL,
            updated_at TIMESTAMP DEFAULT NOW()
        )
    """)
    # Réglages du barème de notation (poids / cible / plancher d'un critère pour un poste).
    db.execute("""
        CREATE TABLE IF NOT EXISTS bareme_reglages (
            poste TEXT NOT NULL,
            critere TEXT NOT NULL,
            poids DOUBLE PRECISION NOT NULL,
            cible DOUBLE PRECISION NOT NULL,
            plancher DOUBLE PRECISION NOT NULL DEFAULT 0,
            PRIMARY KEY (poste, critere)
        )
    """)
    # Sauvegardes automatiques des matchs (instantanés compressés, les 12 derniers sont gardés)
    # + petit registre clé/valeur (date du dernier téléchargement manuel…).
    db.execute("""
        CREATE TABLE IF NOT EXISTS app_backups (
            id SERIAL PRIMARY KEY,
            created_at TEXT NOT NULL,
            kind TEXT NOT NULL,
            n_matches INTEGER NOT NULL DEFAULT 0,
            data BYTEA NOT NULL
        )
    """)
    db.execute("CREATE TABLE IF NOT EXISTS app_kv (key TEXT PRIMARY KEY, value TEXT)")
    # Couleur attribuée à chaque joueur sur la page Surfeurs (toujours la même, d'un match à l'autre).
    db.execute("""
        CREATE TABLE IF NOT EXISTS surfeur_couleurs (
            nom TEXT PRIMARY KEY,
            couleur TEXT NOT NULL
        )
    """)
    # Une ligne = un point d'étape (3 à 4 par saison, comme sur le cahier papier) : notes
    # + commentaires par catégorie technique (JSON en texte plutôt qu'une colonne par
    # catégorie, pour ne pas avoir à migrer le schéma si les catégories évoluent un jour),
    # plus objectifs et entraînements spécifiques pour la période.
    db.execute("""
        CREATE TABLE IF NOT EXISTS ppid_rugby_evals (
            id SERIAL PRIMARY KEY,
            player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
            period_label TEXT NOT NULL,
            eval_date TEXT,
            ratings TEXT NOT NULL DEFAULT '{}',
            objectifs TEXT,
            entrainements TEXT,
            created_by TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """)
    # Même principe pour le physique, avec deux notes par catégorie et par période
    # (coach / auto-évaluation) stockées ensemble dans le même JSON : le staff renseigne
    # "coach", le joueur renseigne lui-même "auto" depuis son espace (voir
    # ppid_physical_auto_update()) — jamais l'inverse.
    db.execute("""
        CREATE TABLE IF NOT EXISTS ppid_physical_evals (
            id SERIAL PRIMARY KEY,
            player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
            period_label TEXT NOT NULL,
            eval_date TEXT,
            ratings TEXT NOT NULL DEFAULT '{}',
            commentaires TEXT,
            axe_musculation TEXT,
            axe_terrain TEXT,
            created_by TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """)
    # Cahier d'entretien : journal chronologique des briefings, retours/préparations de
    # match et entretiens individuels avec le joueur (page 2 du cahier papier du club).
    # Distinct du suivi de tâches (charges_items, staff uniquement) : ici, rédigé par le
    # staff mais VISIBLE par le joueur (voir player_evaluations()), comme le reste du PPID.
    db.execute("""
        CREATE TABLE IF NOT EXISTS ppid_entretiens (
            id SERIAL PRIMARY KEY,
            player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
            entretien_date TEXT NOT NULL,
            entretien_type TEXT NOT NULL,
            notes TEXT,
            created_by TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT
        )
    """)
    # Identifiant d'origine des lignes reprises depuis la mini-application du staff (cahier
    # hébergé sur Claude) : permet de réimporter le même fichier plusieurs fois sans créer de
    # doublons — une ligne déjà importée est mise à jour au lieu d'être recréée.
    for table in ("ppid_rugby_evals", "ppid_physical_evals", "ppid_entretiens", "charges_items", "documents"):
        db.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS ext_id TEXT")
    # Couleur d'écriture choisie par le rédacteur pour chaque texte saisi (objectifs,
    # commentaires, notes d'entretien, tâches…) : JSON {champ: couleur}, ex.
    # {"objectifs": "rouge", "commentaire__plaquage": "vert"}. Un champ absent = noir.
    for table in ("ppid_rugby_evals", "ppid_physical_evals", "ppid_entretiens", "charges_items"):
        db.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS couleurs TEXT")
    # Points d'étape rugby saisis avec l'ancienne grille de critères : remis en face des
    # bons critères de la grille d'octobre 2026 (une seule fois).
    _ppid_migrer_grille_2026(db)
    _migrer_talonneur_pourcentages(db)
    # Octobre 2026 : les accès donnés aux coachs voient tout le site (une seule fois ; réglable ensuite par accès).
    db.execute("CREATE TABLE IF NOT EXISTS app_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    if not db.execute("SELECT 1 FROM app_migrations WHERE name = 'staff_acces_complet_2026'").fetchone():
        db.execute("UPDATE staff_accounts SET scope = 'complet' WHERE scope = 'cahier'")
        db.execute("INSERT INTO app_migrations (name, applied_at) VALUES ('staff_acces_complet_2026', %s)",
                   (datetime.utcnow().isoformat(),))
    # Groupes de joueurs par défaut (l'admin peut en ajouter d'autres ensuite).
    for default_group in ("Avants", "Trois-quarts"):
        db.execute(
            "INSERT INTO player_groups (name, created_at) VALUES (%s, %s) ON CONFLICT (name) DO NOTHING",
            (default_group, datetime.utcnow().isoformat()),
        )
    db.commit()
    db.close()


@app.route("/")
def landing():
    last, todo = None, []
    if session.get("logged_in") and not session.get("is_player") and not session.get("demo_forced"):
        try:
            last = get_db().execute("SELECT * FROM matches ORDER BY COALESCE(match_date, created_at) DESC, id DESC LIMIT 1").fetchone()
            if last is not None and session.get("is_admin"):
                todo = [t["label"] for t in match_todo(_row_to_match(last)) if not t["ok"]]
        except Exception:
            last = None
    return render_template("landing.html", last_match=last, last_todo=todo)


@app.route("/matchs")
def index():
    db = get_db()
    rows = db.execute("SELECT * FROM matches ORDER BY COALESCE(match_date, created_at) DESC, id DESC").fetchall()
    opponents = sorted({r["opponent"] for r in rows})
    competitions = sorted({r["competition"] for r in rows if r["competition"]})
    return render_template("index.html", matches=rows, opponents=opponents, competitions=competitions)


@app.route("/upload", methods=["GET", "POST"])
@admin_required
def upload():
    if request.method == "GET":
        return render_template("upload.html", compo_prevue_ok=any(_compo_prevue_get(get_db())["slots"]))
    file = request.files.get("xml_file")
    opponent = request.form.get("opponent", "").strip()
    if not file or file.filename == "":
        flash("Merci de sélectionner un fichier XML Sportscode.", "error")
        return redirect(url_for("upload"))
    if not opponent:
        flash("Merci d'indiquer le nom de l'adversaire.", "error")
        return redirect(url_for("upload"))
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    ts = datetime.utcnow().strftime("%Y%m%d%H%M%S")
    safe_name = f"{ts}_{secure_filename(file.filename) or 'match.xml'}"
    save_path = os.path.join(UPLOAD_DIR, safe_name)
    file.save(save_path)
    try:
        parsed = parse_sportscode_xml(save_path)
    except Exception as exc:
        flash(f"Erreur lors de la lecture du fichier XML : {exc}", "error")
        return redirect(url_for("upload"))
    stats, players = aggregate_match_stats(parsed["instances"])
    zones = aggregate_zones(parsed["instances"])
    row_order = player_row_order(parsed["instances"], parsed.get("row_order"))
    db = get_db()
    cur = db.execute(
        """INSERT INTO matches
           (created_at, match_date, own_team, opponent, competition, venue, own_team_tag,
            filename, total_instances, stats_json, players_json, zones_json, instances_json,
            row_order_json)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING id""",
        (
            datetime.utcnow().isoformat(),
            request.form.get("match_date") or None,
            request.form.get("own_team") or parsed["own_team_tag"] or "Union Bordeaux Begles",
            opponent,
            request.form.get("competition") or None,
            request.form.get("venue") or None,
            parsed["own_team_tag"],
            file.filename,
            len(parsed["instances"]),
            json.dumps(stats),
            json.dumps(players),
            json.dumps(zones),
            json.dumps(parsed["instances"]),
            json.dumps(row_order),
        ),
    )
    match_id = cur.fetchone()["id"]
    db.execute("UPDATE matches SET match_type = %s, hudl_url = %s WHERE id = %s",
               (_type_match(request.form.get("match_type")), _hudl_url(request.form.get("hudl_url")), match_id))
    db.commit()
    flash("Match importé avec succès.", "success")
    if _apply_compo_prevue(db, match_id):
        flash("La composition préparée à l'avance a été appliquée : il reste à saisir les minutes et les cartons.", "success")
    return redirect(url_for("match_detail", match_id=match_id))


@app.route("/upload-ubb", methods=["GET", "POST"])
@admin_required
def upload_ubb():
    """Import d'un match UBB : un seul fichier XML "Équipe - Action" (convention
    différente de celle de Nice, voir parser_ubb.py). Le score se saisit à la main,
    il n'est pas reconstruit depuis le fichier."""
    if request.method == "GET":
        return render_template("upload_ubb.html", compo_prevue_ok=any(_compo_prevue_get(get_db())["slots"]))
    file = request.files.get("xml_file")
    opponent = request.form.get("opponent", "").strip()
    if not file or file.filename == "":
        flash("Merci de sélectionner un fichier XML Sportscode.", "error")
        return redirect(url_for("upload_ubb"))
    if not opponent:
        flash("Merci d'indiquer le nom exact de l'adversaire tel qu'il apparaît dans le fichier.", "error")
        return redirect(url_for("upload_ubb"))
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    ts = datetime.utcnow().strftime("%Y%m%d%H%M%S")
    safe_name = f"{ts}_{secure_filename(file.filename) or 'match.xml'}"
    save_path = os.path.join(UPLOAD_DIR, safe_name)
    file.save(save_path)
    try:
        instances = parse_ubb_xml(save_path)
        overview = compute_ubb_overview(instances, own_team="Union Bordeaux Begles", opp_team=opponent)
    except Exception as exc:
        flash(f"Erreur lors de la lecture du fichier XML : {exc}", "error")
        return redirect(url_for("upload_ubb"))

    def _to_int(raw):
        raw = (raw or "").strip()
        if raw == "":
            return None
        try:
            return int(raw)
        except ValueError:
            return None

    db = get_db()
    cur = db.execute(
        """INSERT INTO matches
           (created_at, match_date, own_team, opponent, competition, venue, own_team_tag,
            filename, total_instances, ubb_overview_json, score_own, score_opp, score_ht)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING id""",
        (
            datetime.utcnow().isoformat(),
            request.form.get("match_date") or None,
            CLUB_FULL_NAME,
            opponent,
            request.form.get("competition") or None,
            request.form.get("venue") or None,
            "Union Bordeaux Begles",
            file.filename,
            len(instances),
            json.dumps(overview),
            _to_int(request.form.get("score_own")),
            _to_int(request.form.get("score_opp")),
            request.form.get("score_ht") or None,
        ),
    )
    match_id = cur.fetchone()["id"]
    db.execute("UPDATE matches SET match_type = %s, hudl_url = %s WHERE id = %s",
               (_type_match(request.form.get("match_type")), _hudl_url(request.form.get("hudl_url")), match_id))
    db.commit()
    flash("Match UBB importé avec succès.", "success")
    if _apply_compo_prevue(db, match_id):
        flash("La composition préparée à l'avance a été appliquée : il reste à saisir les minutes et les cartons.", "success")
    return redirect(url_for("match_detail", match_id=match_id))


_DISC_IND_CACHE = {}
_DISC_IND_LOCK = threading.Lock()


def _cle_disc_ind(row):
    """Empreinte des seules données dont dépend la discipline individuelle d'un match : tant que
    rien n'a changé, on ne la recalcule pas (c'était fait à CHAQUE chargement de CHAQUE match)."""
    import hashlib
    h = hashlib.md5()
    for col in ("instances_json", "manual_stats_json", "composition_json", "row_order_json", "player_match_stats_json"):
        h.update((str(row.get(col) or "")).encode("utf-8", "replace"))
        h.update(b"\x00")
    return (row.get("id"), h.hexdigest())


def _empreinte_ligne(row):
    """Empreinte de TOUTES les colonnes d'un match : change dès que quoi que ce soit change (données
    XML, saisies manuelles, date, adversaire...). Sert de clé aux résultats gardés en mémoire/en base."""
    h = hashlib.md5()
    for col in sorted(row.keys()):
        h.update(col.encode("utf-8"))
        h.update(b"=")
        h.update(str(row[col] if row[col] is not None else "").encode("utf-8", "replace"))
        h.update(b"\x00")
    return h.hexdigest()


MATCH_TYPES = {"championnat": "Championnat", "amical": "Amical", "autre": "Autre"}


def _type_match(valeur):
    v = (valeur or "").strip().lower()
    return v if v in MATCH_TYPES else "championnat"


def _est_amical(m):
    return (m.get("match_type") or "championnat") == "amical"


def _hors_amicaux(matchs):
    """Matchs servant de référence (moyennes, « vs saison », notes) : les amicaux n'y entrent pas."""
    return [m for m in matchs if not _est_amical(m)]


# Un même joueur tagué sous plusieurs orthographes dans les XML Sportscode : ses stats sont regroupées sous
# le nom retenu (clé = nom normalisé : minuscules, sans accents). Appliqué à la lecture, rien n'est modifié en base.
ALIAS_JOUEURS = {
    "alifenety": "Alifanety", "alefenty": "Alifanety",
    "tambo fantcho": "Tambo Fancho",
    "combrick": "Combrink", "combrinck": "Combrink",
    "coetze": "Coetzee",
}
# Le nom retenu lui-même est aussi une clé : « COMBRINK » (autre casse dans un XML) se regroupe avec « Combrink ».
ALIAS_JOUEURS.update({_parser._normalize_tag(v).casefold(): v for v in set(ALIAS_JOUEURS.values())})


def _alias_joueur(code):
    return ALIAS_JOUEURS.get(_parser._normalize_tag(code).casefold(), code) if code else code


def _appliquer_alias_joueurs(m):
    """Réécrit, dans les instances et l'ordre des boutons d'un match, les orthographes alternatives d'un
    joueur vers son nom retenu (voir ALIAS_JOUEURS). Les instances concernées sont copiées."""
    out = []
    for inst in m.get("instances") or []:
        code = inst.get("code_raw")
        nouveau = _alias_joueur(code)
        if nouveau != code:
            inst = dict(inst)
            inst["code_raw"] = nouveau
            if inst.get("category") == code:
                inst["category"] = nouveau
        out.append(inst)
    m["instances"] = out
    vus, ordre = set(), []
    for n in m.get("row_order") or []:
        n = _alias_joueur(n)
        if n not in vus:
            vus.add(n)
            ordre.append(n)
    m["row_order"] = ordre


def _row_to_match(row):
    cle_disc = _cle_disc_ind(row)
    emp = _empreinte_ligne(row)
    m = dict(row)
    m["stats"] = json.loads(m.pop("stats_json") or "{}")
    m["players"] = json.loads(m.pop("players_json") or "{}")
    m["zones"] = json.loads(m.pop("zones_json") or "{}")
    m["instances"] = json.loads(m.pop("instances_json") or "[]")
    m["manual_stats"] = json.loads(m.pop("manual_stats_json", None) or "{}")
    m["composition"] = json.loads(m.pop("composition_json", None) or "[]")
    m["row_order"] = json.loads(m.pop("row_order_json", None) or "[]")
    m["player_match_stats"] = json.loads(m.pop("player_match_stats_json", None) or "{}")
    m["ubb_overview"] = json.loads(m.pop("ubb_overview_json", None) or "{}")
    m["_cle_row"] = emp
    _appliquer_alias_joueurs(m)
    # Nouvelle grille de codage individuelle : ses labels sont réécrits aussi dans l'ancienne écriture, pour
    # que toutes les pages lisent les deux grilles (voir parser.traduire_grille). Rien n'est modifié en base.
    m["instances"] = _parser.traduire_grille(m["instances"])
    m["instances"] = _parser.marquer_contenu(m["instances"], emp)
    _poser_discipline_indiv(m, cle_disc)
    return m


def _poser_discipline_indiv(m, cle=None):
    """La Discipline collective du match fait foi pour les pénalités des fiches individuelles : on
    pose le détail {joueur: {off, def, autre}} sur la 1re instance (lu par
    parser.compute_player_attack_table). Sans discipline collective : None (labels des joueurs)."""
    ins = m.get("instances") or []
    if not ins:
        return
    if cle is not None:
        with _DISC_IND_LOCK:
            if cle in _DISC_IND_CACHE:
                ins[0]["_disc_ind"] = copy.deepcopy(_DISC_IND_CACHE[cle])
                return
    detail = None
    try:
        d = compute_discipline(ins, m.get("row_order"), m.get("player_match_stats"), m.get("composition"),
                               (m.get("manual_stats") or {}).get("discipline"))
        if d and d.get("team") and (d["team"].get("own") is not None):
            detail = {r["code"]: r["split"] for r in d["rows"] if r.get("code") and sum(r["split"].values())}
    except Exception:
        detail = None
    ins[0]["_disc_ind"] = detail
    if cle is not None:
        with _DISC_IND_LOCK:
            if len(_DISC_IND_CACHE) >= 200:
                _DISC_IND_CACHE.clear()
            _DISC_IND_CACHE[cle] = copy.deepcopy(detail)


@app.teardown_request
def _vider_memos_parser(exc=None):
    """Fin de requête : on libère les résultats mémorisés par le parseur (références aux instances)."""
    import parser as _parser_mod
    _parser_mod.vider_memos()


def _hudl_url(valeur):
    """Lien Hudl du match : accepté seulement s'il commence par https:// (sinon vide)."""
    v = (valeur or "").strip()
    return v if v.lower().startswith("https://") else None


def _hudl_offset(valeur):
    """Décalage en secondes entre le temps du XML et celui de la vidéo Hudl (peut être négatif)."""
    try:
        return max(-7200, min(7200, int(str(valeur).strip())))
    except (TypeError, ValueError):
        return 0


@app.template_filter("tps_video")
def _tps_video(sec, decalage=0):
    """Secondes → « 47:12 » (ou « 1:02:05 »), décalage Hudl compris."""
    try:
        s = max(0, int(round(float(sec) + float(decalage or 0))))
    except (TypeError, ValueError):
        return ""
    h, m, s = s // 3600, (s % 3600) // 60, s % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _get_match_or_404(match_id):
    db = get_db()
    row = db.execute("SELECT * FROM matches WHERE id = %s", (match_id,)).fetchone()
    if row is None:
        abort(404)
    return _row_to_match(row)


def _no_instances_guard(match):
    """Les matchs importés avant la mise à jour 'secteurs' n'ont pas d'instances brutes stockées."""
    return not match["instances"]


@app.route("/match/<int:match_id>")
def match_detail(match_id):
    match = _get_match_or_404(match_id)
    if match.get("ubb_overview"):
        return render_template("match_ubb.html", match=match, ov=match["ubb_overview"])
    sections = []
    for section_name, cats in CATEGORY_SECTIONS.items():
        section_rows = []
        for cat in cats:
            data = match["stats"].get(cat)
            if not data:
                continue
            own = data.get("own", {"count": 0})
            adv = data.get("adverse", {"count": 0})
            neutral = data.get("neutral", {"count": 0})
            if own.get("count", 0) == 0 and adv.get("count", 0) == 0 and neutral.get("count", 0) == 0:
                continue
            help_text = CATEGORY_HELP.get(cat, "")
            section_rows.append({"category": cat, "own": own, "adverse": adv, "neutral": neutral, "help": help_text})
        if section_rows:
            sections.append({
                "name": section_name,
                "icon": SECTION_ICONS.get(section_name, ""),
                "help": SECTION_HELP.get(section_name, ""),
                "rows": section_rows,
            })
    top_players = sorted(match["players"].items(), key=lambda x: -x[1]["count"])[:15]
    highlights = generate_highlights(match["stats"], match["own_team"], match["opponent"])
    radar = compute_radar_metrics(match["stats"])
    score = None
    score_source = None
    score_needs_manual = False
    phase_timing = None
    dashboard = None
    baseline = None
    momentum = None
    momentum_svg = None
    discipline_override = None
    plaquage_override = None
    possession_override = None
    review = None
    if match["instances"]:
        score = compute_score(match["instances"])
        own_points, adverse_points, score_source, own_tries, adverse_tries = _resolve_match_score(match)
        if score_source:
            # Score indisponible via l'ancien calcul (nouvelle convention de tagging) :
            # on prend le score saisi à la main / recalculé, et le nombre d'essais
            # fiable (voir compute_new_convention_tries) plutôt que le "0-0" trompeur.
            score = {"own": own_points or 0, "adverse": adverse_points or 0,
                     "own_tries": own_tries, "adverse_tries": adverse_tries}
        elif score["own"] == 0 and score["adverse"] == 0 and (own_tries or adverse_tries):
            # Des essais sont tagués (nouvelle convention) mais aucun score n'a
            # encore été saisi à la main : on le signale plutôt que d'afficher un
            # 0-0 qui laisserait croire que le match s'est vraiment terminé 0-0.
            score_needs_manual = True
        phase_timing = compute_phase_timing(match["instances"])
        dashboard = compute_overview_dashboard(match["instances"], score)
        if score_source or score_needs_manual:
            dashboard["score_detail"]["own"]["tries"] = own_tries
            dashboard["score_detail"]["adverse"]["tries"] = adverse_tries
            # Transformations / pénalités / drops : reconstruits depuis le XML (labels
            # "Points" de la convention 2026), puis écrasés par la saisie manuelle du
            # staff là où elle existe (correction d'un oubli de tagging).
            new_score = compute_new_convention_score(match["instances"])
            if new_score:
                for side in ("own", "adverse"):
                    dashboard["score_detail"][side].update(new_score["detail"][side])
            manual_stats = match.get("manual_stats") or {}
            for side in ("own", "adverse"):
                for kind in ("conversions", "penalties", "drops"):
                    for suffix in ("", "_att"):
                        value = manual_stats.get(f"{kind}{suffix}_{side}_manual")
                        if value is not None:
                            dashboard["score_detail"][side][f"{kind}{suffix}"] = value
        # Métriques façon page "REVIEW" du rapport vidéo (touches, mêlées, discipline,
        # franchissements, offloads, gain de ligne d'avantage), fiables pour la nouvelle
        # convention de tagging (Journée 1+) — on vient remplacer les cases correspondantes
        # du tableau de bord existant, qui restent à 0/— sinon (ancien classifieur muet sur
        # ces codes). Volontairement absents : détail offensif/défensif de la discipline,
        # occupation du terrain, répartition des points par quart-temps (voir échange avec
        # le staff — pas taguable simplement avec cette convention).
        overview_new = compute_new_convention_overview(match["instances"])
        if overview_new:
            dashboard["lineout"]["own"]["success_rate"] = overview_new["touches"]["own"]["pct"]
            dashboard["lineout"]["adverse"]["success_rate"] = overview_new["touches"]["adverse"]["pct"]
            dashboard["scrum"]["own"]["won_pct"] = overview_new["melees"]["own"]["pct"]
            dashboard["scrum"]["adverse"]["won_pct"] = overview_new["melees"]["adverse"]["pct"]
            dashboard["gain_line"] = overview_new["gain_line"]
            dashboard["break"] = overview_new["break"]
            dashboard["offload"] = overview_new["offload"]
            if overview_new["pdb"]["own"] or overview_new["pdb"]["adverse"]:
                dashboard["lost_balls_own"] = overview_new["pdb"]["own"]
                dashboard["lost_balls_adverse"] = overview_new["pdb"]["adverse"]
            discipline_override = {
                "own": {"count": overview_new["discipline"]["own"]},
                "adverse": {"count": overview_new["discipline"]["adverse"]},
            }
            if overview_new["possession"]["own_pct"] is not None:
                # % de possession = temps total "UBB POSSESSION" vs "ADV POSSESSION".
                possession_override = {
                    "own": overview_new["possession"]["own_seconds"],
                    "adverse": overview_new["possession"]["adverse_seconds"],
                }
                if overview_new["possession"]["by_period"]:
                    dashboard["possession_by_period"] = overview_new["possession"]["by_period"]
            if overview_new["ball_in_play"]["duration"]:
                # Temps de jeu effectif : codes "BIP" du XML (l'ancien calcul cherchait
                # des séquences "Ball In Play", absentes de cette convention).
                dashboard["ball_in_play"] = overview_new["ball_in_play"]
                if overview_new["ball_in_play"]["sequences"]:
                    dashboard["bip_sequences"] = overview_new["ball_in_play"]["sequences"]
            if overview_new["occupation"]["own_pct"] is not None:
                # Occupation = temps de jeu passé dans le camp adverse, déduit des zones
                # (ROUGE/COP = notre camp, RUMBLE/GOLD = camp adverse, et inversement
                # pour les zones en "A"). Les clés "…_events" sont conservées telles
                # quelles pour le camembert existant, qui n'en tire qu'un pourcentage —
                # elles portent ici des secondes et non un nombre d'événements.
                dashboard["occupation"] = {
                    "own_events": overview_new["occupation"]["own_seconds"],
                    "adverse_events": overview_new["occupation"]["adverse_seconds"],
                    "own_pct": overview_new["occupation"]["own_pct"],
                    "adverse_pct": overview_new["occupation"]["adverse_pct"],
                }
                if overview_new["occupation"]["by_period"]:
                    dashboard["occupation_by_period"] = overview_new["occupation"]["by_period"]
            if overview_new["plaquage"]["total"]:
                # Réussite au plaquage = snipers réussis / (réussis + ratés).
                plaquage_override = {
                    "success_rate": overview_new["plaquage"]["pct"],
                    "reussi": overview_new["plaquage"]["reussis"],
                    "total": overview_new["plaquage"]["total"],
                }
        # "Points par entrée" : avec la nouvelle convention, l'entrée de référence est
        # l'entrée en zone Gold (22m) et non l'ancienne zone RAID, qui n'est plus taguée
        # (d'où le 0 entrée / "—" affiché jusqu'ici). On réutilise exactement le calcul
        # de la page Zone Gold pour que les deux pages affichent le même chiffre.
        zone_gold = compute_zone_gold_log(match["instances"], own_points=own_points,
                                          adverse_points=adverse_points,
                                          overrides=(match.get("manual_stats") or {}).get("zone_gold"))
        if zone_gold:
            dashboard["points_per_entry"] = zone_gold["own"]["points_par_entree"]
            dashboard["points_per_entry_adverse"] = zone_gold["adverse"]["points_par_entree"]
            dashboard["entries"] = zone_gold["own"]["total"]
            dashboard["entries_adverse"] = zone_gold["adverse"]["total"]
            dashboard["entries_label"] = "zone Gold"
            # Points marqués à la suite des entrées (codes de score rattachés), et
            # non le score total du match — voir compute_zone_gold_log.
            dashboard["entry_points"] = zone_gold["own"]["points"]
            dashboard["entry_points_adverse"] = zone_gold["adverse"]["points"]
            dashboard["entry_points_missing"] = (zone_gold["own"]["essais_sans_points"]
                                                 + zone_gold["adverse"]["essais_sans_points"])
        review = _build_review(overview_new, score, zone_gold)
        if review:
            review["assets"] = _review_assets(match)
        matches_with_instances, _, _, _ = _season_context()
        baseline = _calcul_autres_matchs("baseline", compute_match_baseline, _hors_amicaux(matches_with_instances), match_id)
        # Courbe momentum : demande un modèle de tagging spécifique (voir parser.py,
        # section MOMENTUM) — un match codé avec un autre gabarit renvoie quand même un
        # résultat, mais avec des indicateurs à 0 et une alerte de conformité dans
        # momentum['alerts'] plutôt qu'un chiffre silencieusement faux.
        momentum = compute_momentum(match["instances"], libelle=match["opponent"])
        if momentum:
            momentum_svg = render_momentum_svg(momentum)
    score_timeline = score_timeline_svg = None
    try:
        score_timeline = compute_score_timeline(match["instances"])
        if score_timeline:
            score_timeline_svg = render_score_timeline_svg(score_timeline, adverse_name=match["opponent"] or "Adversaire")
    except Exception:
        score_timeline = score_timeline_svg = None
    return render_template(
        "match.html", match=match, sections=sections, top_players=top_players,
        highlights=highlights, radar=radar, score=score, phase_timing=phase_timing,
        phase_icons=PHASE_ICONS, phase_help=PHASE_HELP, dashboard=dashboard,
        baseline=baseline, momentum=momentum, momentum_svg=momentum_svg,
        score_timeline=score_timeline, score_timeline_svg=score_timeline_svg,
        score_source=score_source, score_needs_manual=score_needs_manual,
        manual=match.get("manual_stats") or {},
        discipline_override=discipline_override, plaquage_override=plaquage_override,
        possession_override=possession_override, review=review,
        has_instances=not _no_instances_guard(match),
    )


# Poste affiché sur la page BILAN des joueurs, d'après le numéro de la compo (1 à 15) ;
# les remplaçants (16 à 23) prennent leur poste dans l'effectif du club (SQUAD_ROSTER).
POSTE_PAR_NUMERO = {
    1: "Pilier", 2: "Talonneur", 3: "Pilier", 4: "2e ligne", 5: "2e ligne",
    6: "3e ligne", 7: "3e ligne", 8: "3e ligne", 9: "Demi de mêlée", 10: "Ouvreur",
    11: "Ailier", 12: "Centre", 13: "Centre", 14: "Ailier", 15: "Arrière",
}
POSTE_EFFECTIF_LIBELLE = {
    "Pilier": "Pilier", "Talonneur": "Talonneur", "2ème ligne": "2e ligne", "3ème ligne": "3e ligne",
    "Charnière": "Charnière", "Centre": "Centre", "Ailier/Arrière": "Ailier / arrière",
}


def _joueur_nom_affiche(xml_name, comp_name=None):
    """« L.FUKWAMOKO » -> « L.Fukwamoko », sinon le nom tel qu'écrit dans la compo
    (« Silvain Pouvreau », « Pouye-Tokotuu »), à défaut le code du XML en casse normale."""
    def _casse(txt):
        return " ".join("-".join(part[:1].upper() + part[1:].lower() for part in mot.split("-")) for mot in txt.split())
    if "." in xml_name:
        prefixe, _sep, reste = xml_name.rpartition(".")
        return f"{prefixe.upper()}.{_casse(reste)}"
    return comp_name.strip() if comp_name else _casse(xml_name)


# Poste du club (liste « Joueurs et accès ») -> catégorie utilisée par les pages stats.
PPID_VERS_POSTE_EFFECTIF = {
    "Pilier": "Pilier", "Talon": "Talonneur", "2L": "2ème ligne", "3LC": "3ème ligne",
    "3LA": "3ème ligne", "9": "Charnière", "10": "Charnière", "12-13": "Centre",
    "11-14": "Ailier/Arrière", "15": "Ailier/Arrière",
}


def _site_postes():
    """[(prénom, nom, catégorie)] des joueurs dont le poste est réglé dans ☰ →
    Administration → Joueurs et accès (champ modifiable). Lu une seule fois par requête."""
    if not hasattr(g, "_site_postes"):
        rows = get_db().execute(
            "SELECT first_name, last_name, ppid_position FROM players WHERE ppid_position IS NOT NULL AND ppid_position <> ''"
        ).fetchall()
        g._site_postes = [((r["first_name"] or "").strip(), (r["last_name"] or "").strip(),
                           PPID_VERS_POSTE_EFFECTIF[r["ppid_position"]])
                          for r in rows if r["ppid_position"] in PPID_VERS_POSTE_EFFECTIF]
    return g._site_postes


STATS_POSTES = ["Pilier", "Talonneur", "2ème ligne", "3ème ligne", "Charnière", "Centre", "Ailier/Arrière"]


def _stats_postes_forces():
    """{code joueur en minuscules: poste} réglés à la main (Administration → Postes des
    joueurs), prioritaires sur tout le reste. Lu une seule fois par requête."""
    if not hasattr(g, "_stats_postes_forces"):
        rows = get_db().execute("SELECT code_key, poste FROM stats_player_postes").fetchall()
        g._stats_postes_forces = {r["code_key"]: r["poste"] for r in rows if r["poste"] in STATS_POSTES}
    return g._stats_postes_forces


def _poste_effectif(xml_name, roster=True):
    """Poste d'un code joueur du XML, même si l'ordre des mots diffère (« FANTCHO TAMBO » =
    « Tambo-Fantcho »). Priorité au poste réglé sur le site (modifiable par l'admin), à défaut
    la liste d'effectif du code (SQUAD_ROSTER)."""
    # Les codes du XML sont des noms de famille (« HUTTEAU », « L.FUKWAMOKO » : initiale du
    # prénom en préfixe quand deux joueurs ont le même nom) : on compare au nom de famille,
    # et à « Prénom Nom » en second choix, comme la page Composition.
    forces = _stats_postes_forces()
    if xml_name.strip().casefold() in forces:
        return forces[xml_name.strip().casefold()]
    initiale = xml_name.split(".")[0].strip().casefold() if "." in xml_name else ""
    best, score = None, 0.0
    for prenom, nom, poste in _site_postes():
        if initiale and prenom and prenom[:1].casefold() != initiale:
            continue
        sc = max(_composition_name_score(nom, xml_name), _composition_name_score(f"{prenom} {nom}", xml_name))
        if sc > score:
            best, score = poste, sc
    if score >= 0.8:
        return best
    if not roster:
        return None
    best, score = None, 0.0
    for poste, noms in SQUAD_ROSTER.items():
        for nom in noms:
            sc = _composition_name_score(nom, xml_name)
            if sc > score:
                best, score = poste, sc
    return best if score >= 0.8 else None


def _clean_num(x):
    """Nombre « propre » : entier si la valeur est ronde (3.0 → 3), sinon 1 décimale."""
    x = round(float(x or 0), 1)
    return int(x) if x == int(x) else x


def _nbs(x):
    """Nombre pour affichage dans un texte (« 1,5/2 »)."""
    x = _clean_num(x)
    return str(x).replace(".", ",")


app.jinja_env.filters["nb"] = lambda v: _nbs(v) if isinstance(v, float) else v


def _bilan_familles(att, deff):
    """Réussite par famille d'actions (on n'additionne plus passes, contacts et plaquages dans un
    seul « bilan net ») : contacts + / total ; passes + et = / total ; plaquages réussis / tentés."""
    att, deff = att or {}, deff or {}
    ct = (att.get("contact_plus") or 0) + (att.get("contact_neutre") or 0) + (att.get("contact_minus") or 0)
    ps = ((att.get("passe_plus") or 0) + (att.get("passe_neutre") or 0) + (att.get("passe_minus") or 0)
          + (att.get("passe_ratee") or 0))
    tent = deff.get("plaquage_tentes") or 0
    return {"contact": (att.get("contact_plus") or 0, ct),
            "passes": ((att.get("passe_plus") or 0) + (att.get("passe_neutre") or 0), ps),
            "plaquages": (max(tent - (deff.get("plaquage_rate") or 0), 0), tent)}


def _bilan_slide(player_cards, composition, player_stats, avg=False, minutes_by_name=None):
    """Lignes de la diapo BILAN (page Joueurs) : n°, poste, nom, minutes, volume et bilan
    +/=/- de chaque joueur dans l'ordre de la compo, plus la ligne « Total équipe »."""
    composition = composition or []
    avec_compo = any(composition)
    rows = []
    total = {"actions_codees": 0, "positives": 0, "neutres": 0, "negatives": 0, "total_signees": 0, "bilan_net": 0}
    fam_total = {"contact": [0, 0], "passes": [0, 0], "plaquages": [0, 0]}
    for c in player_cards:
        b = c.get("bilan") or {}
        num = c.get("number")
        comp_name = composition[num - 1] if avec_compo and num and num <= len(composition) else None
        if avec_compo and num and num <= 15:
            poste = POSTE_PAR_NUMERO.get(num, "")
        else:
            poste = POSTE_EFFECTIF_LIBELLE.get(_poste_effectif(c["name"]) or "", "")
        minutes = ((player_stats or {}).get(comp_name) or {}).get("minutes") if comp_name else None
        if minutes_by_name is not None:
            minutes = minutes_by_name.get(c["name"])
        row = {
            "number": num, "poste": poste, "nom": _joueur_nom_affiche(c["name"], comp_name),
            "minutes": minutes or None,
        }
        for k in total:
            row[k] = _clean_num(b.get(k)) if avg else int(b.get(k) or 0)
            total[k] += row[k]
        if not avg:
            row["fam"] = _bilan_familles(c.get("attack"), c.get("defense"))
            for k, (a_, t_) in row["fam"].items():
                fam_total[k][0] += a_
                fam_total[k][1] += t_
        rows.append(row)
    if not avg:
        total["fam"] = {k: tuple(v) for k, v in fam_total.items()}
    if avg:
        total = {k: _clean_num(v) for k, v in total.items()}
    for r in rows + [total]:
        tot = r["total_signees"]
        r["pct"] = {k: (r[k] / tot * 100 if tot else 0) for k in ("positives", "neutres", "negatives")}
    return {"rows": rows, "total": total}


def _activity_slide(bilan_slide, player_cards, activity):
    """Diapo « ACTIVITÉ » : actions codées par joueur et par quart-temps, total, actions par
    minute (si les minutes jouées sont connues), quart-temps le plus chargé et profil sur les
    4 quarts. Mêmes joueurs, même ordre et mêmes n° / poste / nom que la diapo BILAN."""
    quarts = ["0-20", "20-40", "40-60", "60-80"]
    rows = []
    team = {q: 0 for q in quarts}
    for meta, card in zip(bilan_slide["rows"], player_cards):
        a = activity.get(card["name"]) or {}
        per = {q: a.get(q, 0) for q in quarts}
        total = sum(per.values())
        for q in quarts:
            team[q] += per[q]
        mx = max(per.values()) if total else 0
        minutes = meta.get("minutes")
        rows.append({
            **meta, "name": card["name"], "q": per, "total": total,
            "per_min": _nbs(total / minutes) if minutes else None,
            "pic": next((q for q in quarts if per[q] == mx), None) if total else None,
            "bars": [round(100 * per[q] / mx) if mx else 0 for q in quarts],
        })
    team_total = sum(team.values())
    tmx = max(team.values()) if team_total else 0
    return {"quarts": quarts, "rows": rows, "total": {
        "q": team, "total": team_total,
        "pic": next((q for q in quarts if team[q] == tmx), None) if team_total else None}}


# Diapos de détail de la page Joueurs (même mise en page que la diapo BILAN) : un groupe
# = un bandeau de couleur au-dessus de ses colonnes. kind : 'pos' (vert si > 0), 'neg'
# (rouge si > 0), 'num' (neutre), 'pct' (pourcentage, calculé aussi pour l'équipe).
# 'cmp' = (secteur, clé) de la moyenne saison du joueur, pour la flèche ↑ ↓ →.
JOUEURS_SLIDES = [
    {"key": "attaque", "title": "ATTAQUE", "table": "attack", "groups": [
        {"label": "Contact", "cols": [
            {"key": "contact_plus", "label": "+", "kind": "pos"},
            {"key": "contact_neutre", "label": "=", "kind": "num"},
            {"key": "contact_minus", "label": "−", "kind": "neg"},
            {"key": "contact_pct", "label": "% +", "kind": "pct", "cmp": ("attack", "contact_pct")}]},
        {"label": "Franchissement", "cols": [
            {"key": "def_battu", "label": "Déf. battus", "kind": "pos"},
            {"key": "break", "label": "Breaks", "kind": "pos"}]},
        {"label": "Passes", "cols": [
            {"key": "passe_plus", "label": "+", "kind": "pos"},
            {"key": "passe_neutre", "label": "=", "kind": "num"},
            {"key": "passe_minus", "label": "−", "kind": "neg"},
            {"key": "passe_ratee", "label": "Raté", "kind": "neg", "si": "nouvelle"},
            {"key": "passe_pct", "label": "% propres", "kind": "pct", "cmp": ("attack", "passe_pct")}]},
        {"label": "Hors qualité", "si": "nouvelle", "cols": [
            {"key": "passe_break", "label": "Passes break", "kind": "pos"},
            {"key": "passe_decisive", "label": "Décisives", "kind": "pos"}]},
        {"label": "Offload", "si": "non:offload_nv", "cols": [
            {"key": "offload_plus", "label": "+", "kind": "pos"},
            {"key": "offload_neutre", "label": "=", "kind": "num"},
            {"key": "offload_minus", "label": "−", "kind": "neg"}]},
        # Nouvelle grille : Super, + gardé, − gardé, Raté (offload perdu).
        {"label": "Offload", "si": "offload_nv", "cols": [
            {"key": "offload_super", "label": "Super", "kind": "pos"},
            {"key": "offload_garde_plus", "label": "+ gardé", "kind": "pos"},
            {"key": "offload_garde_moins", "label": "− gardé", "kind": "neg"},
            {"key": "offload_perdu", "label": "Raté", "kind": "neg"}]},
        # Quand la qualité des soutiens est codée, soutiens et cartouches ont leur page (Rucks).
        {"label": "Soutien", "si": "non:rucks", "cols": [
            {"key": "soutien_1er", "label": "1er", "kind": "pos"},
            {"key": "soutien_2eme", "label": "2e", "kind": "num"},
            {"key": "soutien_3plus", "label": "3e +", "kind": "num"},
            {"key": "cartouche", "label": "Cartouches", "kind": "num"}]},
        {"label": "Déchet", "cols": [
            {"key": "pdb", "label": "Ball. perdus", "kind": "neg"}]},
    ]},
    {"key": "defense", "title": "DÉFENSE", "table": "defense", "groups": [
        {"label": "Plaquages", "cols": [
            {"key": "plaquage_reussis", "label": "Réussis", "kind": "pos"},
            {"key": "plaquage_rate", "label": "Manqués", "kind": "neg"},
            {"key": "plaquage_tentes", "label": "Tentés", "kind": "num"},
            {"key": "plaquage_pct", "label": "%", "kind": "pct", "cmp": ("defense", "plaquage_pct")}]},
        {"label": "Hauteur", "cols": [
            {"key": "plaquage_bas", "label": "Bas", "kind": "num"},
            {"key": "plaquage_haut", "label": "Haut", "kind": "num"}]},
        {"label": "Qualité", "cols": [
            {"key": "plaquage_dominant", "label": "+", "kind": "pos"},
            {"key": "plaquage_neutre", "label": "=", "kind": "num"},
            {"key": "plaquage_passif", "label": "−", "kind": "neg"}]},
        {"label": "Combattant", "cols": [
            {"key": "combattant_plus", "label": "+", "kind": "pos"},
            {"key": "combattant_neutre", "label": "=", "kind": "num"},
            {"key": "combattant_minus", "label": "−", "kind": "neg"},
            {"key": "combattant_balle", "label": "Balle", "kind": "num"}]},
        {"label": "Chasseur", "cols": [
            {"key": "chasseur_plus", "label": "+", "kind": "pos"},
            {"key": "chasseur_neutre", "label": "=", "kind": "num"},
            {"key": "chasseur_minus", "label": "−", "kind": "neg"}]},
        {"label": "Récup.", "cols": [
            {"key": "ballons_recuperes", "label": "Ballons", "kind": "pos"}]},
    ]},
    # Nouvelle grille : la diapo Défense est déjà pleine (16/9), les nouveaux critères ont la leur.
    {"key": "defense2", "title": "DÉFENSE · AÉRIEN & SANS BALLON", "table": "defense", "si": "nouvelle", "groups": [
        {"label": "Aérien déf.", "cols": [
            {"key": "aer_def_plus", "label": "+", "kind": "pos"},
            {"key": "aer_def_neutre", "label": "=", "kind": "num"},
            {"key": "aer_def_moins", "label": "−", "kind": "neg"}]},
        {"label": "Contre-ruck", "cols": [
            {"key": "contre_ruck", "label": "Gagnés", "kind": "pos"},
            {"key": "contre_ruck_pression", "label": "Pression", "kind": "num"}]},
        {"label": "Ballons", "cols": [
            {"key": "interception", "label": "Interceptions", "kind": "pos"},
            {"key": "ballon_contre", "label": "Contrés", "kind": "pos"}]},
        {"label": "Déchet", "cols": [
            {"key": "erreur_def", "label": "Erreurs déf.", "kind": "neg"}]},
        {"label": "Sans ballon", "cols": [
            {"key": "effort", "label": "Effort", "kind": "pos"}]},
    ]},
    {"key": "conquete", "title": "CONQUÊTE", "table": "ruck", "groups": [
        {"label": "Mêlée off.", "cols": [
            {"key": "melee_off_gagnee", "label": "+", "kind": "pos"},
            {"key": "melee_off_obtenue", "label": "Pén. obt.", "kind": "pos"},
            {"key": "melee_off_perdue", "label": "−", "kind": "neg"},
            {"key": "melee_off_penalisee", "label": "Pénal.", "kind": "neg"}]},
        {"label": "Mêlée déf.", "cols": [
            {"key": "melee_def_gagnee", "label": "+", "kind": "pos"},
            {"key": "melee_def_obtenue", "label": "Pén. obt.", "kind": "pos"},
            {"key": "melee_def_perdue", "label": "−", "kind": "neg"},
            {"key": "melee_def_penalisee", "label": "Pénal.", "kind": "neg"}]},
        {"label": "Touche off.", "cols": [
            {"key": "lancer_gagne", "label": "Lancé +", "kind": "pos"},
            {"key": "lancer_perdu", "label": "Lancé −", "kind": "neg"},
            {"key": "sauteur_plus", "label": "Sauteur +", "kind": "pos"},
            {"key": "sauteur_moins", "label": "Sauteur −", "kind": "neg"},
            {"key": "tqb_plus", "label": "TQB +", "kind": "pos"},
            {"key": "tqb_moins", "label": "TQB −", "kind": "neg"},
            {"key": "lifteur", "label": "Lifteur", "kind": "num"}]},
        {"label": "Touche déf.", "cols": [
            {"key": "sauteur_def_plus", "label": "Sauteur +", "kind": "pos"},
            {"key": "sauteur_def_moins", "label": "Sauteur −", "kind": "neg"},
            {"key": "lifteur_def", "label": "Lifteur", "kind": "num"}]},
    ]},
    {"key": "jeu_au_pied", "title": "JEU AU PIED & MARQUE", "table": "ruck", "groups": [
        {"label": "Jeu au pied", "cols": [
            {"key": "jap_plus", "label": "JAP +", "kind": "pos"},
            {"key": "jap_neutre", "label": "JAP =", "kind": "num"},
            {"key": "jap_moins", "label": "JAP −", "kind": "neg"},
            {"key": "coup_envoi", "label": "Coups d'envoi", "kind": "num"},
            {"key": "recep_ce", "label": "Récep. CE", "kind": "num"}]},
        {"label": "Coup d'envoi", "si": "nouvelle", "cols": [
            {"key": "ce_plus", "label": "+", "kind": "pos"},
            {"key": "ce_neutre", "label": "=", "kind": "num"},
            {"key": "ce_moins", "label": "−", "kind": "neg"},
            {"key": "ce_pct", "label": "% +", "kind": "pct"}]},
        {"label": "Pénaltouche", "si": "nouvelle", "cols": [
            {"key": "pt_plus", "label": "+", "kind": "pos"},
            {"key": "pt_neutre", "label": "=", "kind": "num"},
            {"key": "pt_moins", "label": "−", "kind": "neg"}]},
        {"label": "Réception", "cols": [
            {"key": "rce_plus", "label": "+", "kind": "pos"},
            {"key": "rce_neutre", "label": "=", "kind": "num"},
            {"key": "rce_minus", "label": "−", "kind": "neg"}]},
        {"label": "Aérien", "si": "non:aerien", "cols": [
            {"key": "duels_aer_plus", "label": "+", "kind": "pos"},
            {"key": "duels_aer_neutre", "label": "=", "kind": "num"},
            {"key": "duels_aer_moins", "label": "−", "kind": "neg"}]},
        {"label": "Aérien off.", "si": "aerien", "cols": [
            {"key": "aer_off_plus", "label": "+", "kind": "pos"},
            {"key": "aer_off_neutre", "label": "=", "kind": "num"},
            {"key": "aer_off_moins", "label": "−", "kind": "neg"}]},
        {"label": "Marque", "cols": [
            {"key": "essai", "label": "Essais", "kind": "pos"},
            {"key": "transfo_txt", "label": "Transfo.", "kind": "num"},
            {"key": "penalite_txt", "label": "Pénalités", "kind": "num"},
            {"key": "drop_txt", "label": "Drops", "kind": "num"},
            {"key": "points", "label": "Points", "kind": "pos", "cmp": ("ruck", "points_total")}]},
    ]},
    {"key": "discipline", "title": "DISCIPLINE", "table": "ruck", "groups": [
        {"label": "Fautes", "cols": [
            {"key": "faute_off", "label": "Off.", "kind": "neg"},
            {"key": "faute_def", "label": "Déf.", "kind": "neg"},
            {"key": "faute_conquete", "label": "Conquête", "kind": "neg"}]},
    ]},
]
_SLIDE_GROUP_COLORS = ("navy", "wine", "plum")


def _pct(num, den):
    return round(num / den * 100) if den else None


# Page « Rucks » (grille 2026-27) : qualité + / − de chaque soutien selon son rang d'arrivée, puis des
# cartouches. Même tableau que les diapos de la page Joueurs, mais sur sa propre page ; elle figure
# aussi dans la fiche d'un joueur.
RUCKS_SLIDE = {"key": "rucks", "title": "RUCKS", "table": "attack", "si": "rucks", "groups": [
    {"label": "1er soutien", "cols": [
        {"key": "soutien_1er_plus", "label": "+", "kind": "pos"},
        {"key": "soutien_1er_moins", "label": "−", "kind": "neg"}]},
    {"label": "2e soutien", "cols": [
        {"key": "soutien_2eme_plus", "label": "+", "kind": "pos"},
        {"key": "soutien_2eme_moins", "label": "−", "kind": "neg"}]},
    {"label": "3e soutien et +", "cols": [
        {"key": "soutien_3plus_plus", "label": "+", "kind": "pos"},
        {"key": "soutien_3plus_moins", "label": "−", "kind": "neg"}]},
    {"label": "Total soutiens", "cols": [
        {"key": "soutien_total", "label": "Soutiens", "kind": "num"},
        {"key": "soutien_q_pct", "label": "% +", "kind": "pct"}]},
    {"label": "Cartouches", "cols": [
        {"key": "cartouche", "label": "Nb", "kind": "num"},
        {"key": "cartouche_plus", "label": "+", "kind": "pos"},
        {"key": "cartouche_moins", "label": "−", "kind": "neg"},
        {"key": "cartouche_pct", "label": "% +", "kind": "pct"}]},
]}
# Compteurs qui n'existent que dans la nouvelle grille. Les colonnes qui en dépendent portent une
# condition 'si' : « nouvelle » (au moins une action de la nouvelle grille), « rucks » (qualité des
# soutiens ou des cartouches codée), « aerien » (duels aériens codés off / déf) ; « non:… » = l'inverse,
# pour les colonnes de l'ancienne grille qu'elles remplacent. Un match codé à l'ancienne garde donc
# exactement ses colonnes, et rien ne disparaît d'un match codé à moitié.
GRILLE_NOUVELLE_CLES = {
    "attack": ("passe_ratee", "passe_break", "passe_decisive", "soutien_1er_plus", "soutien_1er_moins",
               "soutien_2eme_plus", "soutien_2eme_moins", "soutien_3plus_plus", "soutien_3plus_moins",
               "cartouche_plus", "cartouche_moins"),
    "defense": ("effort", "erreur_def", "ballon_contre", "contre_ruck_pression",
                "aer_def_plus", "aer_def_neutre", "aer_def_moins"),
    "ruck": ("ce_plus", "ce_neutre", "ce_moins", "aer_off_plus", "aer_off_neutre", "aer_off_moins"),
}


def _grille_nouvelle(totaux_par_table):
    """Vrai si les totaux ({table: {clé: valeur}}) contiennent au moins une action de la nouvelle grille."""
    return any((totaux_par_table.get(t) or {}).get(k) for t, cles in GRILLE_NOUVELLE_CLES.items() for k in cles)


def _grille_drapeaux(totaux_par_table):
    """{'nouvelle', 'rucks', 'aerien'} : ce que les totaux ({table: {clé: valeur}}) contiennent de la nouvelle grille."""
    a = totaux_par_table.get("attack") or {}
    d = totaux_par_table.get("defense") or {}
    u = totaux_par_table.get("ruck") or {}
    return {
        "nouvelle": _grille_nouvelle(totaux_par_table),
        "rucks": any(a.get(k) for k in GRILLE_NOUVELLE_CLES["attack"] if k.startswith(("soutien_", "cartouche_"))),
        # Offload codé avec Super / + gardé / − gardé / Perdu : colonnes propres à cette écriture.
        "offload_nv": any(a.get(k) for k in ("offload_super", "offload_garde_plus", "offload_garde_moins", "offload_perdu")),
        "aerien": any(d.get(k) for k in ("aer_def_plus", "aer_def_neutre", "aer_def_moins"))
                  or any(u.get(k) for k in ("aer_off_plus", "aer_off_neutre", "aer_off_moins")),
    }


def _spec_selon_grille(spec, drapeaux):
    """Spec d'une diapo réduite aux groupes et colonnes qui s'appliquent (condition 'si', voir ci-dessus).
    None si la diapo entière ne s'applique pas."""
    def garde(x):
        cond = x.get("si")
        if not cond:
            return True
        if cond.startswith("non:"):
            return not drapeaux.get(cond[4:])
        return bool(drapeaux.get(cond))
    if not garde(spec):
        return None
    groupes = []
    for g in spec["groups"]:
        if garde(g):
            cols = [c for c in g["cols"] if garde(c)]
            if cols:
                groupes.append({**g, "cols": cols})
    return {**spec, "groups": groupes} if groupes else None


def _detail_derives(table, ligne):
    """Copie d'une ligne joueur complétée des champs calculés qu'affichent les colonnes de JOUEURS_SLIDES :
    plaquages réussis (dominant + neutre + passif) et tirs au but en « réussis/tentés »."""
    src = dict(ligne or {})
    if table == "attack":
        # Page Rucks : part de soutiens « + » parmi les soutiens qualifiés, idem pour les cartouches.
        sp = sum(src.get(k, 0) or 0 for k in ("soutien_1er_plus", "soutien_2eme_plus", "soutien_3plus_plus"))
        sm = sum(src.get(k, 0) or 0 for k in ("soutien_1er_moins", "soutien_2eme_moins", "soutien_3plus_moins"))
        src["soutien_total"] = sum(src.get(k, 0) or 0 for k in ("soutien_1er", "soutien_2eme", "soutien_3plus"))
        src["soutien_q_pct"] = _pct(sp, sp + sm)
        cp, cm = src.get("cartouche_plus", 0) or 0, src.get("cartouche_moins", 0) or 0
        src["cartouche_pct"] = _pct(cp, cp + cm)
    if table == "defense":
        src["plaquage_reussis"] = (src.get("plaquage_dominant", 0) + src.get("plaquage_neutre", 0)
                                   + src.get("plaquage_passif", 0))
    if table == "ruck":
        cp, cn, cm = src.get("ce_plus", 0) or 0, src.get("ce_neutre", 0) or 0, src.get("ce_moins", 0) or 0
        src["ce_pct"] = _pct(cp, cp + cn + cm)
        src["transfo_txt"] = (f"{_nbs(src.get('transfo_reussies', 0))}/{_nbs(src.get('transfo_tentees', 0))}"
                              if src.get("transfo_tentees") else 0)
        src["penalite_txt"] = (f"{_nbs(src.get('penalite_reussies', 0))}/{_nbs(src.get('penalite_tentees', 0))}"
                               if src.get("penalite_tentees") else 0)
        src["drop_txt"] = (f"{_nbs(src.get('drop_reussis', 0))}/{_nbs(src.get('drop_tentes', 0))}"
                           if src.get("drop_tentes") else 0)
    return src


def _joueurs_detail_slides(bilan_slide, player_cards, tables, avg=False, specs=None):
    """Une diapo par secteur (attaque / défense / conquête) avec les mêmes joueurs, dans
    le même ordre et avec les mêmes n° / poste / nom que la diapo BILAN. Un joueur sans
    action dans un secteur garde sa ligne (cases « · »)."""
    slides = []
    drapeaux = _grille_drapeaux({k: t.get("totals") for k, t in tables.items()})
    for spec in (JOUEURS_SLIDES if specs is None else specs):
        spec = _spec_selon_grille(spec, drapeaux)
        if spec is None:
            continue
        by_name = {r["name"]: r for r in tables[spec["table"]]["rows"]}
        cols = [c for g in spec["groups"] for c in g["cols"]]
        rows = []
        for meta, card in zip(bilan_slide["rows"], player_cards):
            src = _detail_derives(spec["table"], by_name.get(card["name"]))
            rows.append({**meta, "name": card["name"], "v": {c["key"]: src.get(c["key"]) for c in cols},
                         "low": bool(src.get("plaquage_low_sample")) if src else False})
        tot = {}
        for c in cols:
            if c["kind"] != "pct" and not c["key"].endswith("_txt"):
                tot[c["key"]] = (_clean_num(sum(float(r["v"].get(c["key"]) or 0) for r in rows)) if avg
                                 else sum(int(r["v"].get(c["key"]) or 0) for r in rows))
        t = lambda k: tot.get(k, 0)
        if spec["table"] == "attack":
            tot["contact_pct"] = _pct(t("contact_plus"), t("contact_plus") + t("contact_neutre") + t("contact_minus"))
            passes = sum(float(r.get("passes") or 0) for r in by_name.values())
            tot["passe_pct"] = _pct(t("passe_plus") + t("passe_neutre"), passes)
            sp = t("soutien_1er_plus") + t("soutien_2eme_plus") + t("soutien_3plus_plus")
            sm = t("soutien_1er_moins") + t("soutien_2eme_moins") + t("soutien_3plus_moins")
            tot["soutien_q_pct"] = _pct(sp, sp + sm)
            tot["cartouche_pct"] = _pct(t("cartouche_plus"), t("cartouche_plus") + t("cartouche_moins"))
        elif spec["table"] == "defense":
            tot["plaquage_pct"] = _pct(t("plaquage_reussis"), t("plaquage_tentes"))
        elif spec["table"] == "ruck":
            reus = sum(float((by_name.get(c["name"]) or {}).get("transfo_reussies") or 0) for c in player_cards)
            tent = sum(float((by_name.get(c["name"]) or {}).get("transfo_tentees") or 0) for c in player_cards)
            tot["transfo_txt"] = f"{_nbs(reus)}/{_nbs(tent)}" if tent else 0
            for cle, k_ok, k_tent in (("penalite_txt", "penalite_reussies", "penalite_tentees"),
                                      ("drop_txt", "drop_reussis", "drop_tentes")):
                ok = sum(float((by_name.get(c["name"]) or {}).get(k_ok) or 0) for c in player_cards)
                tt = sum(float((by_name.get(c["name"]) or {}).get(k_tent) or 0) for c in player_cards)
                tot[cle] = f"{_nbs(ok)}/{_nbs(tt)}" if tt else 0
        groups = [{**g, "color": _SLIDE_GROUP_COLORS[i % 3]} for i, g in enumerate(spec["groups"])]
        slides.append({**spec, "groups": groups, "cols": cols, "rows": rows, "total": tot})
    return slides


# Ordre des diapos du PDF « rapport complet » : l'ordre des onglets du rapport (nom de la route de chaque page).
RAPPORT_PDF_PAGES = [("match_presentation", "Présentation"), ("match_detail", "Vue d'ensemble"), ("match_bilan_attaque", "Bilan attaque"),
                     ("match_zone_gold", "Zone Gold"), ("match_surfeurs", "Surfeurs"),
                     ("match_possessions", "Nos possessions"), ("match_bilan_defense", "Bilan défense"),
                     ("match_csc", "CSC"), ("match_discipline", "Discipline"), ("match_touches", "Touches"),
                     ("match_melees", "Mêlées"), ("match_tirs", "Tirs au but"), ("match_jap", "Jeu au pied"),
                     ("match_joueurs", "Joueurs")]


@app.route("/match/<int:match_id>/rapport-pdf")
def match_rapport_pdf(match_id):
    """Rapport complet d'un match en une seule suite de diapos 16/9 (ouvre la fenêtre d'enregistrement en PDF)."""
    match = _get_match_or_404(match_id)
    pages = [{"url": url_for(ep, match_id=match_id), "label": lab} for ep, lab in RAPPORT_PDF_PAGES]
    # Pages de garde (couverture et fin) : générées ici, pas dans une page du rapport.
    try:
        own, adv, *_ = _resolve_match_score(match)
    except Exception:
        own = adv = None
    assets = _review_assets(match)
    d = match.get("match_date")
    date_txt = (d.strftime("%d/%m/%Y") if hasattr(d, "strftime") else (f"{str(d)[8:10]}/{str(d)[5:7]}/{str(d)[0:4]}" if d else ""))
    own_team = match["own_team"] or ""
    cover = {
        "own_name": own_team, "opponent": match["opponent"] or "",
        "own_abbr": "UBB" if "bordeaux" in own_team.lower() else own_team[:3].upper(),
        "own": own if own is not None else "—", "adverse": adv if adv is not None else "—",
        "own_crest": assets["own_crest"], "adverse_crest": assets["adverse_crest"],
        "journee": (match.get("journee") or "").strip(), "date": date_txt,
        "venue": ("À l'extérieur" if (match.get("venue") or "").strip().lower().startswith("ext") else
                  ("À domicile" if (match.get("venue") or "").strip() else "")),
        "club": CLUB_FULL_NAME,
    }
    return render_template("match_rapport_pdf.html", match=match, pages=pages, cover=cover)


@app.route("/match/<int:match_id>/rucks")
def match_rucks(match_id):
    """Page Rucks d'un match : qualité des soutiens par rang d'arrivée et des cartouches (grille 2026-27)."""
    return match_joueurs(match_id, seulement="rucks")


@app.route("/match/<int:match_id>/joueurs")
def match_joueurs(match_id, seulement=None):
    match = _get_match_or_404(match_id)
    if _no_instances_guard(match):
        flash("Ce match a été importé avant la mise à jour détaillée par secteur : réimporte le fichier XML pour voir cette page.", "error")
        return redirect(url_for("match_detail", match_id=match_id))
    attack_table = compute_player_attack_table(match["instances"])
    defense_table = compute_player_defense_table(match["instances"])
    ruck_table = compute_player_ruck_table(match["instances"])
    bilan_table = compute_player_bilan_table(match["instances"], attack_table=attack_table,
                                              defense_table=defense_table, ruck_table=ruck_table)
    matches_with_instances, _, _, _ = _season_context()
    player_baselines = _calcul_autres_matchs("baselines-joueurs", compute_player_season_baselines, _hors_amicaux(matches_with_instances), match_id)
    # Ordre d'affichage et numéros : ceux de la composition saisie sur le site (n°1 à n°23,
    # demande de Téo — même logique que la page Discipline), noms rapprochés des codes du
    # XML (« Tambo-Fantcho » = « FANTCHO TAMBO »). Sans composition : ordre des boutons
    # joueurs du fichier Sportscode (row_order). Un joueur du XML absent de la compo est
    # affiché à la suite, sans numéro.
    composition = match.get("composition") or []
    if any(composition):
        xml_players = {r["name"] for t in (bilan_table, attack_table, defense_table, ruck_table) for r in t["rows"]}
        ordered_names = composition_ordered_names(composition, xml_players, match.get("row_order"))
    else:
        ordered_names = match.get("row_order")
    player_cards = build_player_cards(
        bilan_table, attack_table, defense_table, ruck_table, ordered_names=ordered_names)
    # Mêmes tableaux de détail, mais classés dans cet ordre au lieu de l'ordre
    # alphabétique brut des tableaux compute_player_*_table.
    attack_table = {**attack_table, "rows": order_rows_by_reference_order(attack_table["rows"], ordered_names)}
    defense_table = {**defense_table, "rows": order_rows_by_reference_order(defense_table["rows"], ordered_names)}
    ruck_table = {**ruck_table, "rows": order_rows_by_reference_order(ruck_table["rows"], ordered_names)}
    bilan_table = {**bilan_table, "rows": order_rows_by_reference_order(bilan_table["rows"], ordered_names)}
    bilan_slide = _bilan_slide(player_cards, composition, match.get("player_match_stats"))
    # Page Rucks du match = seulement « Rucks par zone » ; le détail individuel des rucks (soutiens par rang,
    # cartouches) est dans la page Joueurs, après les autres secteurs.
    detail_slides = _joueurs_detail_slides(bilan_slide, player_cards,
                                           {"attack": attack_table, "defense": defense_table, "ruck": ruck_table},
                                           specs=[] if seulement == "rucks" else JOUEURS_SLIDES + [RUCKS_SLIDE])
    activity_slide = _activity_slide(bilan_slide, player_cards, compute_player_activity(match["instances"]))
    # Contrôle du codage (admin) : seulement pour un match codé avec la nouvelle grille, où chaque action
    # doit avoir sa qualité ; dans l'ancienne grille, une action sans qualité était un « = » voulu.
    controle = []
    if session.get("is_admin") and not seulement and _grille_nouvelle(
            {"attack": attack_table.get("totals"), "defense": defense_table.get("totals"), "ruck": ruck_table.get("totals")}):
        controle = _parser.controle_codage(match["instances"])
    ruck_zones = None
    if seulement == "rucks":
        rz = _parser.compute_ruck_zones(match["instances"])
        if rz:
            noms = [r["name"] for r in ruck_table["rows"]]
            rows = []
            for r in order_rows_by_reference_order([{"name": n} for n in rz["joueurs"] if n], ordered_names):
                rows.append({"nom": _joueur_nom_affiche(r["name"]), "zones": rz["joueurs"][r["name"]],
                             "total": sum(sum(v[:3]) + v[5] for v in rz["joueurs"][r["name"]].values())})
            rz = {**rz, "rows": rows, "ordre": _parser.RUCK_ZONES_ORDRE}
            ruck_zones = rz
    return render_template("match_joueurs.html", match=match, attack_table=attack_table, bilan_slide=bilan_slide,
                           ruck_zones=ruck_zones,
                           seulement=seulement, controle=controle,
                           detail_slides=detail_slides, activity_slide=activity_slide,
                           defense_table=defense_table, ruck_table=ruck_table,
                           bilan_table=bilan_table,
                           player_baselines=player_baselines, player_cards=player_cards,
                           chasses_saisies=_chasses_saisies(match), chasse_seuil=CHASSE_SEUIL_KMH,
                           chasses_noms={r["name"].strip().casefold(): r["name"]
                                         for r in ruck_table["rows"]})


# ---- Chasses relevées au GPS (collées depuis l'outil du staff) ------------------------------
CHASSE_SEUIL_KMH = 24      # une chasse « validée » est menée à plus de 24 km/h (demande des coachs)
_CH_RATIO = re.compile(r"(\d+)\s*/\s*(\d+)")
_CH_VITESSE = re.compile(r"\d{1,2}[.,]\d")


def _ch_cellules(ligne):
    return [c.strip() for c in (ligne.split("\t") if "\t" in ligne else re.split(r"\s{2,}", ligne))]


def _ch_rapprocher(texte, noms):
    """« HERAUD Maxime » / « SILVAIN POUVREAU Hugo » -> code joueur du XML. On essaie le nom entier,
    puis en retirant les mots de la fin (le prénom), et on garde le meilleur rapprochement."""
    mots = texte.replace("…", " ").split()
    best, score = None, 0.0
    for k in range(len(mots), 0, -1):
        cand = " ".join(mots[:k])
        for n in noms:
            sc = _composition_name_score(cand, n)
            if sc > score:
                best, score = n, sc
    if score >= 0.8:
        return best
    # Nom tronqué par l'outil GPS (« PERDIGON LE … ») : on le retrouve dans l'effectif (« Perdigon Le Naour »)
    # puis on rapproche ce nom complet des codes du XML (« LE NAOUR »).
    debut = _name_key(texte.replace("…", " ").replace(".", " "))
    if len(debut) >= 6:
        for noms_poste in SQUAD_ROSTER.values():
            for r in noms_poste:
                if _name_key(r).startswith(debut):
                    for n in noms:
                        sc = _composition_name_score(r, n)
                        if sc > score:
                            best, score = n, sc
    return best if score >= 0.8 else None


def _parser_chasses_colle(texte, noms_xml):
    """Tableau des chasses collé depuis l'outil GPS : une ligne par joueur. On lit en priorité la
    colonne « > 24 » (« 4/6 » = 4 chasses sur 6 au-dessus du seuil) ; sinon on compte les Vmax de
    chaque chasse de la ligne (la moyenne en fin de ligne est reconnue et écartée).
    Renvoie ({code joueur: {"n": chasses, "rapides": au-dessus du seuil}}, lignes non rapprochées)."""
    # Capture d'écran lue dans le navigateur : « NOM <tab> % ». Seul le pourcentage de chasses au-dessus du seuil
    # est connu (pas le nombre de chasses) : il est combiné au nombre de chasses codées dans le XML.
    lignes = [l for l in texte.splitlines() if l.strip()]
    if lignes and (_ch_cellules(lignes[0]) + [""])[1].replace(" ", "") == "%%>%d" % CHASSE_SEUIL_KMH:
        out, inconnus = {}, []
        for ligne in lignes[1:]:
            cells = _ch_cellules(ligne)
            if len(cells) < 2:
                continue
            m = re.fullmatch(r"(\d{1,3})\s*%?", cells[1].strip())
            if not m or int(m.group(1)) > 100:
                continue
            nom = _ch_rapprocher(cells[0], noms_xml)
            if not nom:
                inconnus.append(cells[0])
                continue
            out[nom.strip().casefold()] = {"n": 0, "rapides": 0, "pct": int(m.group(1))}
        return out, inconnus
    col_seuil = None
    for ligne in texte.splitlines():
        cells = _ch_cellules(ligne)
        for i, c in enumerate(cells):
            k = c.replace(" ", "")
            if k == ">%d" % CHASSE_SEUIL_KMH:
                col_seuil = i
        if col_seuil is not None:
            break
    out, inconnus = {}, []
    for ligne in texte.splitlines():
        cells = _ch_cellules(ligne)
        if len(cells) < 2 or not re.search(r"[A-Za-zÀ-ÿ]", cells[0]):
            continue
        if "joueur" in _normalize_tag(cells[0]).casefold():
            continue
        ratios = [(int(m.group(1)), int(m.group(2))) for c in cells for m in [_CH_RATIO.fullmatch(c.replace(" ", ""))] if m]
        choisi = None
        if col_seuil is not None and col_seuil < len(cells):
            m = _CH_RATIO.fullmatch(cells[col_seuil].replace(" ", ""))
            if m:
                choisi = (int(m.group(1)), int(m.group(2)))
        if choisi is None and ratios:
            choisi = ratios[-1]          # dernière colonne « a/b » = le seuil le plus haut
        if choisi is not None:
            rapides, total = choisi
        else:
            vitesses = [float(v.replace(",", ".")) for c in cells[1:] for v in _CH_VITESSE.findall(c)]
            if len(vitesses) > 1:
                # Dernière valeur ≈ moyenne des précédentes : c'est la colonne « Moy Vmax », pas une chasse.
                moy = sum(vitesses[:-1]) / len(vitesses[:-1])
                if abs(vitesses[-1] - moy) <= 0.15:
                    vitesses = vitesses[:-1]
            total = len(vitesses)
            rapides = sum(1 for v in vitesses if v > CHASSE_SEUIL_KMH)
        nom = _ch_rapprocher(cells[0], noms_xml)
        if not nom:
            if total or rapides:
                inconnus.append(cells[0])
            continue
        out[nom.strip().casefold()] = {"n": total, "rapides": rapides}
    return out, inconnus


def _chasses_saisies(match):
    return ((match.get("manual_stats") or {}).get("chasses") or {})


def _injecter_chasses(m, cle_joueur, rows):
    """Chasses relevées au GPS : elles remplacent le comptage du XML et ajoutent les chasses
    menées au-dessus du seuil, pour le critère « Chasses à + de 24 km/h » des ailiers."""
    saisie = _chasses_saisies(m).get(cle_joueur)
    if not saisie:
        return rows
    out = dict(rows)
    ruck = dict(out.get("ruck") or {})
    if saisie.get("pct") is not None:
        # Pourcentage seul (capture d'écran) : on garde le nombre de chasses codées dans le XML.
        ruck["chasses_rapides"] = (ruck.get("chasses") or 0) * saisie["pct"] / 100.0
    else:
        ruck["chasses"] = saisie.get("n") or 0
        ruck["chasses_rapides"] = saisie.get("rapides") or 0
    ruck["chasses_gps"] = 1
    ruck["chasses_match"] = max(ruck.get("chasses_match") or 0, 1)
    out["ruck"] = ruck
    return out


@app.route("/match/<int:match_id>/chasses/saisie", methods=["POST"])
@admin_required
def match_chasses_saisie(match_id):
    match = _get_match_or_404(match_id)
    texte = request.form.get("tableau", "")
    manual = match.get("manual_stats") or {}
    if request.form.get("effacer"):
        manual.pop("chasses", None)
        db = get_db()
        db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
        db.commit()
        flash("Chasses GPS effacées pour ce match.", "success")
        return redirect(url_for("match_joueurs", match_id=match_id))
    noms = sorted({r["name"] for r in compute_player_ruck_table(match["instances"])["rows"]}
                  | {r["name"] for r in compute_player_attack_table(match["instances"])["rows"]})
    data, inconnus = _parser_chasses_colle(texte, noms)
    if not data:
        flash("Aucun joueur reconnu dans ce tableau. Colle les lignes du tableau des chasses "
              "(une ligne par joueur, avec la colonne « > 24 »).", "error")
        return redirect(url_for("match_joueurs", match_id=match_id))
    manual["chasses"] = data
    db = get_db()
    db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
    db.commit()
    tot = sum(v["n"] for v in data.values())
    if any("pct" in v for v in data.values()):
        msg = f"Chasses ≥ {CHASSE_SEUIL_KMH} km/h enregistrées (en %) : {len(data)} joueurs."
    else:
        msg = f"Chasses GPS enregistrées : {len(data)} joueurs, {tot} chasses dont {sum(v['rapides'] for v in data.values())} au-dessus de {CHASSE_SEUIL_KMH} km/h."
    if inconnus:
        msg += " Joueurs non reconnus (ignorés) : " + ", ".join(inconnus[:6]) + "."
    flash(msg, "success" if not inconnus else "error")
    return redirect(url_for("match_joueurs", match_id=match_id))


def _composition_groups():
    """Joueurs proposés sur la page Composition, rangés par poste en tenant compte des
    réglages faits sur le site (Joueurs et accès, Postes des joueurs (stats)) ; à défaut,
    le poste de la liste d'effectif. Les joueurs réglés sur le site mais absents de la liste
    d'effectif sont ajoutés. Les homonymes (L. et M. Fukwamoko) sont proposés avec l'initiale du XML."""
    ordre = list(SQUAD_POSITION_ORDER)
    doubles = {}
    for poste, noms in SQUAD_ROSTER.items():
        for n in noms:
            doubles[n] = doubles.get(n, 0) + 1
    groupes = {p: [] for p in ordre}
    connus = []
    # Homonymes (Fukwamoko, Poigneau) : le XML les distingue par l'initiale du prénom
    # (« L.FUKWAMOKO », « M.FUKWAMOKO »). On les propose sous cette forme dans la liste, avec
    # le poste réglé sur le site ; à défaut, les postes de la liste d'effectif dans l'ordre.
    postes_roster = {}
    for poste, noms in SQUAD_ROSTER.items():
        for n in noms:
            postes_roster.setdefault(n, []).append(poste)
    eclates = set()
    for n, postes in postes_roster.items():
        if len(postes) < 2:
            continue
        initiales = sorted({prenom[:1].upper() for prenom, nom, _c in _site_postes()
                            if prenom and _composition_name_score(n, nom) >= 0.8})
        if len(initiales) != len(postes) and n == "Fukwamoko":
            initiales = ["L", "M"]  # initiales utilisées dans les XML
        if len(initiales) == len(postes):
            for ini, poste_def in zip(initiales, postes):
                code = f"{ini}.{n}"
                groupes.setdefault(_poste_effectif(code, roster=False) or poste_def, []).append(code)
                connus.append(code)
            eclates.add(n)
    for poste, noms in SQUAD_ROSTER.items():
        for n in noms:
            if n in eclates:
                continue
            cible = poste if doubles[n] > 1 else (_poste_effectif(n) or poste)
            groupes.setdefault(cible, []).append(n)
            connus.append(n)

    def _inconnu(nom):
        jetons = set(_name_key(nom.split(".")[-1]).split())
        for c in connus:
            cj = set(_name_key(c).split())
            if _composition_name_score(c, nom) >= 0.8 or (jetons and (jetons <= cj or cj <= jetons)):
                return False
        return True
    extras = [nom for _prenom, nom, _cat in _site_postes() if nom]
    extras += [r["name"] for r in get_db().execute("SELECT name FROM stats_player_postes").fetchall()]
    for nom in extras:
        if _inconnu(nom):
            connus.append(nom)
            groupes.setdefault(_poste_effectif(nom) or ordre[-1], []).append(nom)
    return [{"position": p, "players": [{"name": n, "jiff": is_jiff(n)} for n in sorted(groupes[p], key=str.casefold)]}
            for p in ordre if groupes.get(p)]


@app.route("/composition-prevue", methods=["GET", "POST"])
def compo_prevue():
    """Composition du prochain match, saisie avant le match ; appliquée toute seule à l'import du XML."""
    db = get_db()
    if request.method == "POST":
        if not session.get("is_admin"):
            flash("Connecte-toi pour enregistrer la composition.", "error")
            return redirect(url_for("login", next=request.path))
        if request.form.get("action") == "vider":
            db.execute("DELETE FROM app_kv WHERE key = %s", (COMPO_PREVUE_KEY,))
            db.commit()
            flash("Composition prévue effacée.", "success")
            return redirect(url_for("compo_prevue"))
        selected = (request.form.getlist("player") + [""] * 23)[:23]
        postes = (request.form.getlist("poste_joue") + [""] * 23)[:23]
        stats = {n: {"poste": postes[i]} for i, n in enumerate(selected) if n and postes[i] in STATS_POSTES}
        _kv_set(db, COMPO_PREVUE_KEY, json.dumps({
            "adversaire": request.form.get("adversaire", "").strip(), "slots": selected, "stats": stats}))
        db.commit()
        flash("Composition prévue enregistrée : elle sera appliquée au prochain import de XML.", "success")
        return redirect(url_for("compo_prevue"))
    d = _compo_prevue_get(db)
    return render_template("compo_prevue.html", slots=d["slots"], adversaire=d["adversaire"],
                           player_stats=d["stats"], filled_count=sum(1 for s in d["slots"] if s),
                           all_players=_composition_groups(), stats_postes=list(STATS_POSTES))


@app.route("/match/<int:match_id>/composition", methods=["GET", "POST"])
def match_composition(match_id):
    match = _get_match_or_404(match_id)
    if request.method == "POST":
        if not session.get("is_admin"):
            flash("Connecte-toi pour valider la composition.", "error")
            return redirect(url_for("login", next=request.path))
        selected = request.form.getlist("player")
        selected = (selected + [""] * 23)[:23]  # toujours 23 emplacements (n°1 à n°23)
        minutes_in = (request.form.getlist("minutes") + [""] * 23)[:23]
        yellow_in = (request.form.getlist("yellow") + [""] * 23)[:23]
        red_in = (request.form.getlist("red") + [""] * 23)[:23]
        poste_in = (request.form.getlist("poste_joue") + [""] * 23)[:23]
        def _to_int(v):
            try:
                return max(0, int(v))
            except (TypeError, ValueError):
                return 0
        player_stats = {}
        for i, name in enumerate(selected):
            if not name:
                continue
            player_stats[name] = {
                "minutes": _to_int(minutes_in[i]),
                "yellow": _to_int(yellow_in[i]),
                "red": _to_int(red_in[i]),
            }
            if poste_in[i] in STATS_POSTES:  # poste principal tenu ce match (radar saison)
                player_stats[name]["poste"] = poste_in[i]
        db = get_db()
        db.execute(
            "UPDATE matches SET composition_json = %s, player_match_stats_json = %s WHERE id = %s",
            (json.dumps(selected), json.dumps(player_stats), match_id),
        )
        db.commit()
        flash("Composition enregistrée.", "success")
        return redirect(url_for("match_composition", match_id=match_id))
    slots = (match.get("composition") or [])[:23]
    slots = slots + [""] * (23 - len(slots))
    all_players = _composition_groups()
    filled_count = sum(1 for p in slots if p)
    player_stats = match.get("player_match_stats") or {}
    return render_template("match_composition.html", match=match, all_players=all_players,
                           slots=slots, filled_count=filled_count, player_stats=player_stats,
                           stats_postes=list(STATS_POSTES))


def _fmt_fr(value, decimals=1, suffix="", always_decimals=False):
    """Nombre au format du rapport vidéo : virgule décimale, et troncature plutôt
    qu'arrondi — c'est ce que fait le rapport (17/21 y est affiché 80,9 % et non
    81 %, 40/13 donne 3,07 et non 3,08). Les pourcentages ronds perdent leurs
    décimales ("50 %"), les points par entrée les gardent toujours ("1,00")."""
    if value is None:
        return "—"
    value = float(value)
    if decimals and (always_decimals or value != int(value)):
        factor = 10 ** decimals
        truncated = int(value * factor) / factor
        text = f"{truncated:.{decimals}f}".replace(".", ",")
    else:
        text = str(int(value))
    return f"{text}{suffix}"


# Formats du rapport disponibles dans les gabarits : "15,9" et "1" / "3,07".
app.jinja_env.filters["fr"] = lambda v: _fmt_fr(v, 1)
app.jinja_env.filters["fr2"] = lambda v: _fmt_fr(v, 2)
# Nom affiché pour "qui a fait la modif" (cahier d'entraînement) quand l'email n'est pas
# dans staff_names (ex. compte STAFF_EMAIL/STAFF_PASSWORD historique, sans prénom déclaré) :
# à défaut, la partie avant l'arobase plutôt que l'email complet.
app.jinja_env.filters["email_prefix"] = lambda e: (e or "").split("@")[0].capitalize()

# Palette proposée pour mettre en couleur un texte du cahier d'entraînement (même palette
# que la mini-application Claude). « noir » = couleur normale, jamais stockée.
TEXT_COLORS = {
    "noir": "#1b1b1b",
    "rouge": "#c62828",
    "vert": "#2e7d32",
    "bleu": "#1565c0",
    "orange": "#ef6c00",
    "violet": "#7b1fa2",
}
app.jinja_env.globals["TEXT_COLORS"] = TEXT_COLORS


def _text_colors_view(raw):
    """Décode le JSON de couleurs ({champ: couleur}) en ignorant toute valeur inconnue."""
    if isinstance(raw, dict):
        data = raw
    else:
        try:
            data = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            data = {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if v in TEXT_COLORS and v != "noir"}


def _text_colors_from_form(form):
    """Lit les champs cachés « couleur__<champ> » posés par le sélecteur de couleur des
    formulaires (voir color_pick dans _ppid_rate.html) et renvoie le JSON à stocker, ou None
    si tout est en noir."""
    colors = {}
    for name in form:
        if name.startswith("couleur__"):
            value = (form.get(name) or "").strip()
            if value in TEXT_COLORS and value != "noir":
                colors[name[len("couleur__"):]] = value
    return json.dumps(colors, ensure_ascii=False) if colors else None


def _text_color_class(colors, field):
    """Classe CSS à poser sur un texte affiché : 'txtc txtc-rouge', ou '' si noir."""
    value = colors.get(field) if isinstance(colors, dict) else None
    return f"txtc txtc-{value}" if value in TEXT_COLORS and value != "noir" else ""


app.jinja_env.filters["txtc"] = _text_color_class


def _club_slug(name):
    """Nom de club en identifiant de fichier : "Aviron Bayonnais" -> "aviron-bayonnais"."""
    ascii_name = "".join(c for c in unicodedata.normalize("NFKD", name or "")
                         if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")


SITE_IMAGE_MIMETYPES = {
    "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
    "gif": "image/gif", "svg": "image/svg+xml", "webp": "image/webp",
}
# Un blason n'a aucune raison d'être lourd ; une photo de fond, si.
SITE_IMAGE_MAX_BYTES = {"crest": 2 * 1024 * 1024, "background": 8 * 1024 * 1024}


def _site_image_url(image_key):
    """URL d'une image déposée depuis le site, ou None si elle n'existe pas.

    Les enregistrements au contenu vide sont ignorés : un envoi qui a échoué en cours
    de route laisse une ligne sans données, qui donnerait une image cassée et, pire,
    masquerait l'image livrée avec le site (static/) qui sert de repli."""
    row = get_db().execute(
        "SELECT uploaded_at FROM site_images WHERE image_key = %s AND length(data) > 0",
        (image_key,),
    ).fetchone()
    if not row:
        return None
    # L'horodatage en paramètre force le navigateur à recharger l'image quand elle est
    # remplacée, au lieu de servir l'ancienne version gardée en cache.
    return url_for("site_image", image_key=image_key, v=row["uploaded_at"])


def _club_crest_url(name):
    """URL du blason d'un club : d'abord celui déposé depuis le site, sinon un fichier
    éventuellement posé à la main dans static/clubs/. None si le club n'a pas de blason,
    la page affiche alors une pastille avec son initiale."""
    slug = _club_slug(name)
    if not slug:
        return None
    from_db = _site_image_url(f"club-{slug}")
    if from_db:
        return from_db
    for ext in SITE_IMAGE_MIMETYPES:
        relative = f"clubs/{slug}.{ext}"
        if os.path.exists(os.path.join(app.static_folder, relative)):
            return url_for("static", filename=relative)
    return None


@app.route("/image/<image_key>")
def site_image(image_key):
    """Sert une image déposée depuis le site (blason, fond de page)."""
    row = get_db().execute(
        "SELECT data, mimetype, filename FROM site_images WHERE image_key = %s", (image_key,)
    ).fetchone()
    if not row:
        abort(404)
    data = bytes(row["data"])
    filename = (row["filename"] or image_key).replace('"', "")
    return Response(
        data,
        mimetype=row["mimetype"] or "image/png",
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Content-Length": str(len(data)),
            "Cache-Control": "public, max-age=31536000",
        },
    )


@app.route("/image/<image_key>/upload", methods=["POST"])
@admin_required
def site_image_upload(image_key):
    """Dépôt d'une image depuis le site : blason d'un club (clic sur le logo de la page
    Review) ou fond de cette page. Remplace l'image existante le cas échéant."""
    next_url = _destination_sure(request.form.get("next"), url_for("index"))
    label = (request.form.get("label") or image_key).strip()
    kind = "background" if image_key == "review-bg" else "crest"
    file = request.files.get("image")
    if not file or not file.filename:
        flash("Aucune image sélectionnée.", "error")
        return redirect(next_url)
    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext not in SITE_IMAGE_MIMETYPES:
        flash("Format d'image non reconnu : utilise un PNG, JPG, GIF, WEBP ou SVG.", "error")
        return redirect(next_url)
    data = file.read()
    if not data:
        flash("Le fichier est vide.", "error")
        return redirect(next_url)
    max_bytes = SITE_IMAGE_MAX_BYTES[kind]
    if len(data) > max_bytes:
        flash(f"Image trop lourde ({max_bytes // (1024 * 1024)} Mo maximum) — "
              "réduis-la avant de la déposer.", "error")
        return redirect(next_url)
    db = get_db()
    db.execute(
        """INSERT INTO site_images (image_key, label, filename, mimetype, data, uploaded_by, uploaded_at)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (image_key) DO UPDATE SET
               label = EXCLUDED.label, filename = EXCLUDED.filename,
               mimetype = EXCLUDED.mimetype, data = EXCLUDED.data,
               uploaded_by = EXCLUDED.uploaded_by, uploaded_at = EXCLUDED.uploaded_at""",
        (image_key, label, file.filename, SITE_IMAGE_MIMETYPES[ext],
         psycopg2.Binary(data), session.get("user_email", ""), datetime.utcnow().isoformat()),
    )
    db.commit()
    flash(f"{label} enregistré.", "success")
    return redirect(next_url)


def _review_background_url():
    """Image de fond de la page Review (la photo de stade délavée du rapport) : celle
    déposée depuis le site, sinon un fichier posé à la main dans static/. Optionnelle :
    sans elle, un fond neutre est utilisé."""
    from_db = _site_image_url("review-bg")
    if from_db:
        return from_db
    for filename in ("review-bg.jpg", "review-bg.png", "review-bg.webp"):
        if os.path.exists(os.path.join(app.static_folder, filename)):
            return url_for("static", filename=filename)
    return None


def _review_terrains(overview_new):
    """Données des deux terrains de la page Review (Possession / Occupation) : temps par zone
    de chaque équipe, plus la part de l'UBB par tranche de 20 minutes. None si le match n'a
    pas de zones taguées."""
    poss, occ = overview_new.get("possession") or {}, overview_new.get("occupation") or {}
    zp, zo = poss.get("zones"), occ.get("zones")
    if not zp or not zo or not (sum(zp["own"].values()) + sum(zp["adverse"].values())):
        return None
    ordre = ("ROUGE", "COP", "RUMBLE", "GOLD")

    def _hauteurs(valeurs):
        mx = max(valeurs) or 1
        return [round(v / mx, 3) for v in valeurs]

    ps = [(zp["own"].get(z) or 0, zp["adverse"].get(z) or 0) for z in ordre]
    h = _hauteurs([v for pair in ps for v in pair])
    possession = [{"zone": z, "own": _mmss(o), "adverse": _mmss(a), "own_h": h[2 * i], "adverse_h": h[2 * i + 1]}
                  for i, (z, (o, a)) in enumerate(zip(ordre, ps))]
    # Occupation vue de chaque équipe : temps passé par le ballon dans chaque zone, dans le sens d'attaque
    # de l'équipe (la zone de l'adversaire est ramenée à son équivalent : leur Gold = notre Rouge).
    miroir = {"GOLD": "ROUGE", "RUMBLE": "COP", "COP": "RUMBLE", "ROUGE": "GOLD"}
    os_ = [(zo.get(z) or 0, zo.get(miroir[z]) or 0) for z in ordre]
    ho = _hauteurs([v for pair in os_ for v in pair])
    occupation = [{"zone": z, "own": _mmss(o), "adverse": _mmss(a_), "own_h": ho[2 * i], "adverse_h": ho[2 * i + 1]}
                  for i, (z, (o, a_)) in enumerate(zip(ordre, os_))]

    def _quarts(bloc):
        out = []
        for lab in ("0-20", "20-40", "40-60", "60-80"):
            q = ((bloc.get("by_period") or bloc.get("by_quarter_est") or {})).get(lab)
            out.append({"label": lab, "pct": q["own_pct"] if q else None})
        return out

    est = not (poss.get("by_period") and occ.get("by_period"))
    return {"possession": possession, "occupation": occupation, "quarts_estimes": est,
            "poss_quarts": _quarts(poss), "occ_quarts": _quarts(occ)}


def _build_review(overview_new, score, zone_gold):
    """Tableau de synthèse façon page "REVIEW" du rapport vidéo : les 8 lignes
    comparatives, plus les barres possession et occupation. Renvoie None si le match
    n'est pas tagué avec la nouvelle convention."""
    if not overview_new:
        return None
    touches, melees = overview_new["touches"], overview_new["melees"]
    gold_own = (zone_gold or {}).get("own") or {}
    gold_adv = (zone_gold or {}).get("adverse") or {}

    def _pair(label, own, adverse, decimals=1, suffix="", always_decimals=False):
        return {"label": label,
                "own": _fmt_fr(own, decimals, suffix, always_decimals),
                "adverse": _fmt_fr(adverse, decimals, suffix, always_decimals)}

    def _ratio(numerator, denominator, scale=100):
        """Ratio brut, non arrondi : la troncature d'affichage doit partir de la vraie
        valeur (17/21 = 80,95… doit donner 80,9 % et non 81 %, comme dans le rapport)."""
        if not denominator:
            return None
        return scale * numerator / denominator

    def _conquest(stats):
        decided = stats["won"] + stats["lost"]
        return _ratio(stats["won"], decided)

    rows = [
        _pair("TOUCHES", _conquest(touches["own"]), _conquest(touches["adverse"]), 1, " %"),
        _pair("TQB", _ratio(touches["own"]["tqb_plus"], touches["own"]["won"]),
              _ratio(touches["adverse"]["tqb_plus"], touches["adverse"]["won"]), 1, " %"),
        _pair("MÊLÉES", _conquest(melees["own"]), _conquest(melees["adverse"]), 1, " %"),
        _pair("DISCIPLINES", overview_new["discipline"]["own"], overview_new["discipline"]["adverse"], 0),
        _pair("ESSAIS", score["own_tries"] if score else None,
              score["adverse_tries"] if score else None, 0),
        _pair("BREAK", overview_new["break"]["own"], overview_new["break"]["adverse"], 0),
        # Offloads adverses non codés (pas de ligne adversaire dans la convention) : « — », pas un faux 0.
        _pair("OFFLOAD", overview_new["offload"]["own"], None, 0),
        # Points par entrée : même calcul que la page Zone Gold (essais + transfos +
        # pénalités / drops « 22 »), et plus le score total du match ÷ entrées.
        _pair("POINTS/22", gold_own.get("points_par_entree"), gold_adv.get("points_par_entree"),
              2, always_decimals=True),
    ]
    return {
        "rows": rows,
        "terrains": _review_terrains(overview_new),
        "possession": overview_new["possession"],
        "occupation": overview_new["occupation"],
        # Temps de jeu effectif (mm:ss), affiché au centre du bandeau de score. Absent si le
        # match n'a pas de codes « Ball in play ».
        "ball_in_play": (overview_new.get("ball_in_play") or {}).get("duration_fmt")
                        if (overview_new.get("ball_in_play") or {}).get("duration") else None,
    }


def _review_assets(match):
    """Images optionnelles de la page Review : fond de stade et blasons des deux clubs.
    Chaque élément absent est simplement remplacé par un repli (fond neutre, pastille
    aux initiales), donc la page fonctionne avant même que les visuels soient fournis."""
    return {
        "background": _review_background_url(),
        "own_crest": _club_crest_url(match["own_team"]) or url_for("static", filename="logo.png"),
        "adverse_crest": _club_crest_url(match["opponent"]),
        "own_slug": _club_slug(match["own_team"]),
        "adverse_slug": _club_slug(match["opponent"]),
    }


def _resolve_match_score(match):
    """Score du match + comment on l'a obtenu ('manual' | 'auto' | None), en
    tentant dans l'ordre : saisie manuelle (staff), puis calcul automatique via
    l'ancienne convention de tagging numérotée. Utilisé par la fiche match et par
    Zone Gold pour rester cohérents entre eux.

    Renvoie (own_points, adverse_points, score_source, own_tries, adverse_tries).
    Les essais sont recalculés séparément via compute_new_convention_tries quand
    disponible (fiable même sans score manuel), sinon on retombe sur ceux du
    calcul automatique."""
    manual = match.get("manual_stats") or {}
    own_points = manual.get("score_own_manual")
    adverse_points = manual.get("score_adverse_manual")
    score_source = "manual" if (own_points is not None or adverse_points is not None) else None
    auto_score = compute_score(match["instances"])
    if own_points is None and adverse_points is None:
        # Pas de correction manuelle : score reconstruit depuis le XML. D'abord la
        # convention 2026 ("UBB Essai", "UBB Transfo", "<Adversaire> Pénalité" + label
        # Points — voir compute_new_convention_score), sinon l'ancienne convention
        # numérotée. La saisie manuelle reste possible pour corriger un oubli de tagging.
        new_score = compute_new_convention_score(match["instances"])
        if new_score:
            own_points, adverse_points = new_score["own"], new_score["adverse"]
            score_source = "auto"
        elif auto_score["own"] or auto_score["adverse"]:
            own_points, adverse_points = auto_score["own"], auto_score["adverse"]
            score_source = "auto"
    new_tries = compute_new_convention_tries(match["instances"])
    if new_tries:
        own_tries, adverse_tries = new_tries["own_tries"], new_tries["adverse_tries"]
    else:
        own_tries, adverse_tries = auto_score["own_tries"], auto_score["adverse_tries"]
    return own_points, adverse_points, score_source, own_tries, adverse_tries


@app.route("/match/<int:match_id>/bilan-attaque")
def match_bilan_attaque(match_id):
    """Page "Attaque / Bilan" du rapport vidéo."""
    match = _get_match_or_404(match_id)
    if _no_instances_guard(match):
        flash("Ce match a été importé avant la mise à jour détaillée par secteur : "
              "réimporte le fichier XML pour voir cette page.", "error")
        return redirect(url_for("match_detail", match_id=match_id))
    own_points, adverse_points, _, _, _ = _resolve_match_score(match)
    zone_gold = compute_zone_gold_log(match["instances"], own_points=own_points,
                                      adverse_points=adverse_points,
                                      overrides=(match.get("manual_stats") or {}).get("zone_gold"))
    gold = (zone_gold or {}).get("own") or {}
    # Même formatage que la page Review (troncature comme le rapport), pour que les
    # deux pages n'affichent pas deux valeurs différentes du même chiffre.
    gold_fmt = {
        "total": gold.get("total"),
        "ballons_perdus": gold.get("ballons_perdus"),
        "efficacite": _fmt_fr(gold.get("efficacite"), 1, " %"),
        # Points marqués à la suite des entrées (codes de score rattachés à chaque entrée,
        # voir compute_zone_gold_log) — plus le score total du match.
        "points_par_entree": _fmt_fr(gold.get("points_par_entree"), 2, always_decimals=True),
    } if gold else None
    return render_template(
        "match_bilan_attaque.html", match=match,
        data=compute_bilan_attaque(match["instances"]),
        zone_gold=gold_fmt,
    )


# ---- Surfeurs : où et comment les joueurs touchent le ballon (saisie sur le terrain) -----
# (code, libellé, couleur). Pour ajouter un type de ballon : une ligne ici.
SURFEUR_TYPES = [
    ("E", "Essai", "#e08b2c"), ("P", "Passe", "#7b1b46"), ("J", "Jeu au pied", "#2f5d8a"),
    ("C", "Contact", "#1c4586"), ("O", "Offload", "#2f6b39"), ("DA", "Duel aérien", "#5b5b5b"),
    ("TO", "Turnover", "#d9463c"), ("CE", "Réception CE", "#8a5a1b"), ("EN-A", "En avant", "#a5305f"),
    ("R", "Rebond", "#4a8f8f"),
]


# Couleur par numéro de maillot (titulaires 9 à 15) : la même sur tous les matchs.
SURFEUR_COULEUR_NUMERO = {9: "#7b1b46", 10: "#2f6b39", 11: "#2f5d8a", 12: "#6a3fa0", 13: "#1f8a8a",
                          14: "#d9463c", 15: "#e08b2c"}
# Remplaçants (et joueur hors des numéros 9 à 15) : une couleur propre à chaque joueur, mémorisée.
SURFEUR_PALETTE_BANC = ["#ad8b00", "#455a64", "#c2185b", "#3f51b5", "#558b2f", "#8a5a1b"]


def _surfeur_couleurs(joueurs, autres=()):
    """Couleur de chaque joueur ({nom: #hex}) : celle de son numéro pour les 9 à 15 ; les autres
    reçoivent à leur première apparition une couleur libre de la palette du banc, mémorisée en base."""
    out, banc = {}, []
    for j in joueurs:
        if j["numero"] in SURFEUR_COULEUR_NUMERO:
            out[j["nom"]] = SURFEUR_COULEUR_NUMERO[j["numero"]]
        else:
            banc.append(j["nom"])
    banc = [n for n in dict.fromkeys(banc + [n for n in autres if n and n not in out]) if n]
    if not banc:
        return out
    db = get_db()
    connues = {r["nom"]: r["couleur"] for r in db.execute("SELECT nom, couleur FROM surfeur_couleurs").fetchall()}
    changed = False
    for n in banc:
        if connues.get(n) in SURFEUR_PALETTE_BANC:
            continue
        utilisees = [c for k, c in connues.items() if k != n and c in SURFEUR_PALETTE_BANC]
        couleur = next((c for c in SURFEUR_PALETTE_BANC if c not in utilisees), None) or \
            min(SURFEUR_PALETTE_BANC, key=lambda c: utilisees.count(c))
        db.execute("INSERT INTO surfeur_couleurs (nom, couleur) VALUES (%s, %s) "
                   "ON CONFLICT (nom) DO UPDATE SET couleur = EXCLUDED.couleur", (n, couleur))
        connues[n] = couleur
        changed = True
    if changed:
        db.commit()
    for n in banc:
        out[n] = connues[n]
    return out


def _surfeurs_touches(manual):
    """Touches enregistrées d'un match : [{id, half, x, y, type, player}] (x, y entre 0 et 1 :
    0 = en-but adverse en haut, 1 = notre en-but en bas)."""
    out = []
    codes = {c for c, _l, _k in SURFEUR_TYPES}
    for t in ((manual or {}).get("surfeurs") or {}).get("touches") or []:
        try:
            if t.get("type") in codes and int(t.get("half")) in (1, 2):
                out.append({"id": str(t.get("id") or "")[:24], "half": int(t["half"]),
                            "x": min(1.0, max(0.0, float(t["x"]))), "y": min(1.0, max(0.0, float(t["y"]))),
                            "type": t["type"], "player": str(t.get("player") or "")[:60]})
        except (TypeError, ValueError, KeyError, AttributeError):
            continue
    return out


@app.route("/match/<int:match_id>/surfeurs")
def match_surfeurs(match_id):
    match = _get_match_or_404(match_id)
    own_points, adverse_points, _, _, _ = _resolve_match_score(match)
    # Seuls les trois-quarts sont proposés : n° 9 à 15 titulaires, et sur le banc ceux dont le
    # poste (saisi sur la Composition, sinon habituel) est charnière, centre ou ailier/arrière.
    trois_quarts = {"Charnière", "Centre", "Ailier/Arrière"}
    joueurs = []
    for i, nom in enumerate((match.get("composition") or [])[:23]):
        if not nom:
            continue
        poste = ((match.get("player_match_stats") or {}).get(nom) or {}).get("poste") or _poste_effectif(nom)
        if 9 <= i + 1 <= 15 or (i + 1 > 15 and poste in trois_quarts):
            joueurs.append({"nom": nom, "numero": i + 1})
    # Suivi de saison : nombre de touches saisies sur chaque match, dans l'ordre des matchs.
    suivi = []
    for r in get_db().execute("SELECT id, opponent, match_date, manual_stats_json FROM matches "
                              "WHERE COALESCE(match_type, 'championnat') <> 'amical' OR id = %s "
                              "ORDER BY COALESCE(match_date, created_at), id", (match_id,)).fetchall():
        try:
            n = len(_surfeurs_touches(json.loads(r["manual_stats_json"] or "{}")))
        except ValueError:
            n = 0
        suivi.append({"id": r["id"], "opponent": r["opponent"] or "?", "total": n, "courant": r["id"] == match_id,
                      "crest": _club_crest_url(r["opponent"])})
    # Comme la maquette : le match en cours et les 5 précédents (les plus anciens restent en base).
    idx = next((i for i, s in enumerate(suivi) if s["courant"]), len(suivi) - 1)
    suivi = suivi[max(0, idx - 5): idx + 1]
    # Score de chaque mi-temps : points marqués pendant la période (0-40 puis 40-80 min), d'après
    # les codes de score du XML ; à défaut, le score à la mi-temps saisi à l'import.
    scores_mt = {1: None, 2: None}
    own_q = compute_points_par_quart(match["instances"], "own")
    adv_q = compute_points_par_quart(match["instances"], "adverse")
    if own_q is not None and adv_q is not None:
        for h, qs in ((1, ("0-20", "20-40")), (2, ("40-60", "60-80"))):
            scores_mt[h] = f"{sum(own_q[q] for q in qs)} – {sum(adv_q[q] for q in qs)}"
    elif match.get("score_ht"):
        scores_mt[1] = str(match["score_ht"]).replace("-", " – ")
    touches = _surfeurs_touches(match.get("manual_stats"))
    couleurs = _surfeur_couleurs(joueurs, [t["player"] for t in touches])
    return render_template("match_surfeurs.html", match=match, touches=touches, couleurs=couleurs,
                           types=SURFEUR_TYPES, joueurs=joueurs, suivi=suivi, scores_mt=scores_mt,
                           assets=_review_assets(match),
                           imports=([(k, v.get("label") or k) for k, v in _surfeurs_imports().items()]
                                    if session.get("is_admin") and not touches else []),
                           editable=bool(session.get("is_admin")))


@app.route("/match/<int:match_id>/surfeurs/saisie", methods=["POST"])
@admin_required
def match_surfeurs_save(match_id):
    """Enregistre la liste complète des touches posées sur le terrain (la page renvoie tout
    à chaque ajout, déplacement ou suppression : la liste reste petite)."""
    match = _get_match_or_404(match_id)
    payload = request.get_json(silent=True) or {}
    touches = _surfeurs_touches({"surfeurs": {"touches": (payload.get("touches") or [])[:600]}})
    manual = match.get("manual_stats") or {}
    manual["surfeurs"] = {"touches": touches}
    db = get_db()
    db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
    db.commit()
    return jsonify({"ok": True, "total": len(touches)})


SURFEURS_IMPORT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "surfeurs_import")


def _surfeurs_imports():
    """Saisies de touches déjà faites ailleurs (fichiers data/surfeurs_import/*.json) : {clé: contenu}."""
    out = {}
    try:
        for fn in sorted(os.listdir(SURFEURS_IMPORT_DIR)):
            if fn.endswith(".json"):
                with open(os.path.join(SURFEURS_IMPORT_DIR, fn), encoding="utf-8") as f:
                    out[fn[:-5]] = json.load(f)
    except (OSError, ValueError):
        pass
    return out


@app.route("/match/<int:match_id>/surfeurs/importer", methods=["POST"])
@admin_required
def match_surfeurs_import(match_id):
    """Reprend une saisie existante (positions + types) : chaque couleur du visuel d'origine est
    rattachée au joueur de ce match dont le nom correspond. Refuse d'écraser une saisie en cours."""
    match = _get_match_or_404(match_id)
    payload = request.get_json(silent=True) or {}
    data = _surfeurs_imports().get(str(payload.get("cle") or ""))
    if not data:
        return jsonify({"ok": False, "erreur": "Saisie introuvable."}), 404
    manual = match.get("manual_stats") or {}
    if _surfeurs_touches(manual) and not payload.get("remplacer"):
        return jsonify({"ok": False, "erreur": "Ce match a déjà des touches saisies."}), 409
    compo = [n for n in (match.get("composition") or [])[:23] if n]
    noms, manquants = {}, []
    for couleur, nom in (data.get("joueurs") or {}).items():
        cible = _normalize_name(nom)
        trouve = next((n for n in compo if cible and cible in _normalize_name(n)), None)
        if trouve:
            noms[couleur] = trouve
        else:
            manquants.append(nom)
    if manquants:
        return jsonify({"ok": False, "erreur": "Joueur introuvable dans la composition de ce match : "
                        + ", ".join(manquants)}), 422
    brut = [{"id": f"i{k}", "half": t.get("half"), "x": t.get("x"), "y": t.get("y"), "type": t.get("type"),
             "player": noms.get(t.get("couleur"), "")} for k, t in enumerate(data.get("touches") or [])]
    touches = _surfeurs_touches({"surfeurs": {"touches": brut}})
    manual["surfeurs"] = {"touches": touches}
    db = get_db()
    db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
    db.commit()
    return jsonify({"ok": True, "total": len(touches)})


@app.route("/match/<int:match_id>/bilan-defense")
def match_bilan_defense(match_id):
    """Page "Defense" du rapport vidéo."""
    match = _get_match_or_404(match_id)
    if _no_instances_guard(match):
        flash("Ce match a été importé avant la mise à jour détaillée par secteur : "
              "réimporte le fichier XML pour voir cette page.", "error")
        return redirect(url_for("match_detail", match_id=match_id))
    own_points, adverse_points, _, _, _ = _resolve_match_score(match)
    zone_gold = compute_zone_gold_log(match["instances"], own_points=own_points,
                                      adverse_points=adverse_points,
                                      overrides=(match.get("manual_stats") or {}).get("zone_gold"))
    return render_template(
        "match_bilan_defense.html", match=match,
        data=compute_bilan_defense(match["instances"], adverse_points=adverse_points,
                                   zone_gold=zone_gold),
    )


@app.route("/match/<int:match_id>/possessions")
def match_possessions(match_id):
    match = _get_match_or_404(match_id)
    if _no_instances_guard(match):
        flash("Ce match a été importé avant la mise à jour détaillée par secteur : réimporte le fichier XML pour voir cette page.", "error")
        return redirect(url_for("match_detail", match_id=match_id))
    possessions = compute_possession_log(match["instances"])
    possession_summary = compute_possession_summary(match["instances"])
    board = compute_possession_board(match["instances"], (match.get("manual_stats") or {}).get("possessions"),
                                     (match.get("manual_stats") or {}).get("touches"))
    imports = ([(k, v.get("label") or k) for k, v in _possessions_imports().items()]
               if session.get("is_admin") and board and not (match.get("manual_stats") or {}).get("possessions") else [])
    return render_template("match_possessions.html", match=match, data=possessions,
                           summary=possession_summary, board=board, imports=imports)


@app.route("/match/<int:match_id>/possessions/saisie", methods=["POST"])
@admin_required
def match_possessions_save(match_id):
    """Enregistre une case d'un tableau de « Nos possessions » (section, ligne, champ, valeur)."""
    match = _get_match_or_404(match_id)
    payload = request.get_json(silent=True) or {}
    section, key, field = payload.get("section"), str(payload.get("key") or ""), payload.get("field")
    cols = {sec: {c[0]: c[2] for c in cs} for sec, _t, cs in POSSESSION_BOARD}
    for sec in cols:
        cols[sec]["ton"] = "ton"       # couleur du résultat choisie à la main
    if section not in cols or field not in cols[section] or not re.fullmatch(r"\d+(\.\d+)?|m[12]-\d+", key):
        abort(400)
    value = str(payload.get("value") or "").strip()[:60]
    kind = cols[section][field]
    if kind == "tick" and value not in ("", "ok", "ko"):
        abort(400)
    if kind == "ton" and value not in ("", "pos", "neu", "neg"):
        abort(400)
    if kind in ("txt", "res"):
        value = value.upper()
    manual = match.get("manual_stats") or {}
    entry = manual.setdefault("possessions", {}).setdefault(section, {}).setdefault(key, {})
    if value:
        entry[field] = value
    else:
        entry.pop(field, None)
    db = get_db()
    db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
    db.commit()
    return jsonify({"ok": True, "value": value, "tone": entry.get("ton") or possession_tone(entry.get("resultat"))})


@app.route("/match/<int:match_id>/possessions/ligne", methods=["POST"])
@admin_required
def match_possessions_ligne(match_id):
    """Ajoute (ou supprime) une ligne à la main dans un tableau de « Nos possessions », pour une
    action que le XML ne code pas (ex. un jeu rapide). Seules les lignes ajoutées se suppriment."""
    match = _get_match_or_404(match_id)
    payload = request.get_json(silent=True) or {}
    section, action = payload.get("section"), payload.get("action")
    if section not in {sec for sec, _t, _c in POSSESSION_BOARD} or action not in ("add", "delete"):
        abort(400)
    manual = match.get("manual_stats") or {}
    store = manual.setdefault("possessions", {}).setdefault(section, {})
    if action == "add":
        half = 2 if str(payload.get("half")) == "2" else 1
        n = 1 + max([int(k.split("-")[1]) for k in store if re.fullmatch(r"m[12]-\d+", k)] or [0])
        store[f"m{half}-{n}"] = {}
    else:
        key = str(payload.get("key") or "")
        if not re.fullmatch(r"m[12]-\d+", key):
            abort(400)
        store.pop(key, None)
    db = get_db()
    db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
    db.commit()
    return jsonify({"ok": True})


POSSESSIONS_IMPORT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "possessions_import")


def _possessions_imports():
    out = {}
    try:
        for fn in sorted(os.listdir(POSSESSIONS_IMPORT_DIR)):
            if fn.endswith(".json"):
                with open(os.path.join(POSSESSIONS_IMPORT_DIR, fn), encoding="utf-8") as f:
                    out[fn[:-5]] = json.load(f)
    except (OSError, ValueError):
        pass
    return out


@app.route("/match/<int:match_id>/possessions/importer", methods=["POST"])
@admin_required
def match_possessions_import(match_id):
    """Reprend un tableau déjà saisi sur visuel : les valeurs sont posées dans l'ordre sur les lignes
    créées d'après le XML, section par section. Une section n'est importée que si le nombre de lignes
    de chaque mi-temps est EXACTEMENT le même (sinon tout serait décalé) ; le reste est signalé."""
    match = _get_match_or_404(match_id)
    payload = request.get_json(silent=True) or {}
    data = _possessions_imports().get(str(payload.get("cle") or ""))
    if not data:
        return jsonify({"ok": False, "erreur": "Saisie introuvable."}), 404
    board = compute_possession_board(match["instances"], None) or []
    cols = {sec: {c[0]: c[2] for c in cs} for sec, _t, cs in POSSESSION_BOARD}
    manual = match.get("manual_stats") or {}
    store = manual.setdefault("possessions", {})
    faits, ecarts = [], []
    for sec in board:
        src = (data.get("sections") or {}).get(sec["key"]) or {}
        if not sec["rows"] and (src.get("h1") or src.get("h2")):
            # Action non codée dans le XML (ex. jeu rapide) : on crée les lignes à la main.
            tab = store.setdefault(sec["key"], {})
            n = 0
            for h in (1, 2):
                for vals in src.get(f"h{h}") or []:
                    n += 1
                    entry = {}
                    for f, v in vals.items():
                        if f in cols[sec["key"]] and v not in ("", None):
                            v = str(v).strip()[:60]
                            entry[f] = v.upper() if cols[sec["key"]][f] in ("txt", "res") else v
                        elif f == "ton" and v in ("pos", "neu", "neg"):
                            entry["ton"] = v
                    tab[f"m{h}-{n}"] = entry
            faits.append(sec["title"])
            continue
        for h in (1, 2):
            xml_n = sum(1 for r in sec["rows"] if r["half"] == h)
            src_n = len(src.get(f"h{h}") or [])
            if xml_n != src_n:
                ecarts.append(f"{sec['title']} mi-temps {h} : {xml_n} dans le XML, {src_n} sur le visuel")
        if any(f"{sec['title']} " in e for e in ecarts):
            continue
        for h in (1, 2):
            rows = [r for r in sec["rows"] if r["half"] == h]
            for r, vals in zip(rows, src.get(f"h{h}") or []):
                entry = {}
                for f, v in vals.items():
                    if f in cols[sec["key"]] and v not in ("", None):
                        v = str(v).strip()[:60]
                        entry[f] = v.upper() if cols[sec["key"]][f] in ("txt", "res") else v
                    elif f == "ton" and v in ("pos", "neu", "neg"):
                        entry["ton"] = v
                store.setdefault(sec["key"], {})[r["key"]] = entry
        faits.append(sec["title"])
    if faits:
        db = get_db()
        db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
        db.commit()
    return jsonify({"ok": bool(faits), "importes": faits, "ecarts": ecarts})


@app.route("/match/<int:match_id>/zone-gold")
def match_zone_gold(match_id):
    match = _get_match_or_404(match_id)
    if _no_instances_guard(match):
        flash("Ce match a été importé avant la mise à jour détaillée par secteur : réimporte le fichier XML pour voir cette page.", "error")
        return redirect(url_for("match_detail", match_id=match_id))
    own_points, adverse_points, score_source, _, _ = _resolve_match_score(match)
    zone_gold = compute_zone_gold_log(match["instances"], own_points=own_points, adverse_points=adverse_points,
                                      overrides=(match.get("manual_stats") or {}).get("zone_gold"))
    sans_origine = zone_gold and any(not r.get("origine") for sd in ("own", "adverse") for r in (zone_gold.get(sd) or {}).get("rows", []))
    imports = ([(k, v.get("label") or k) for k, v in _zonegold_imports().items()]
               if session.get("is_admin") and sans_origine else [])
    return render_template("match_zone_gold.html", match=match, data=zone_gold,
                           manual=match.get("manual_stats") or {}, score_source=score_source,
                           gold_choices=ZONE_GOLD_CHOICES, imports=imports)


def _gold_summary_fmt(zone_gold):
    """Chiffres du bloc « Comparatif », formatés comme sur la page (pour la mise à jour
    sans rechargement après une correction)."""
    out = {}
    for side in ("own", "adverse"):
        d = (zone_gold or {}).get(side) or {}
        out[side] = {
            "total": d.get("total"),
            "ballons_perdus": d.get("ballons_perdus"),
            "efficacite": f"{round(d['efficacite'])} %" if d.get("efficacite") is not None else "—",
            "points_par_entree": _fmt_fr(d.get("points_par_entree"), 2) if d.get("points_par_entree") is not None else "—",
        }
    return out


ZONEGOLD_IMPORT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "zonegold_import")


def _zonegold_imports():
    out = {}
    try:
        for fn in sorted(os.listdir(ZONEGOLD_IMPORT_DIR)):
            if fn.endswith(".json"):
                with open(os.path.join(ZONEGOLD_IMPORT_DIR, fn), encoding="utf-8") as f:
                    out[fn[:-5]] = json.load(f)
    except (OSError, ValueError):
        pass
    return out


# Libellés de résultat propres au rapport, rattachés au type de résultat du site.
_ZG_RESULT_ALIAS = {"RETOUR_ZONE_RUMBLE": "PERTE_BALLE", "BRAS_CASSE": "PENALITE_POUR"}


@app.route("/match/<int:match_id>/zone-gold/importer", methods=["POST"])
@admin_required
def match_zone_gold_import(match_id):
    """Reprend les origines d'entrée (« Possession entrée 22m ») d'un rapport Zone Gold déjà établi.
    Les lignes du rapport sont posées dans l'ordre sur les entrées du XML, mi-temps par mi-temps.
    Une équipe n'est importée que si le nombre d'entrées de chaque mi-temps ET leurs résultats
    correspondent exactement (sinon tout serait décalé) ; une origine déjà saisie n'est jamais écrasée."""
    match = _get_match_or_404(match_id)
    payload = request.get_json(silent=True) or {}
    data = _zonegold_imports().get(str(payload.get("cle") or ""))
    if not data:
        return jsonify({"ok": False, "erreur": "Rapport introuvable."}), 404
    manual = match.get("manual_stats") or {}
    gold = manual.setdefault("zone_gold", {})
    z = compute_zone_gold_log(match["instances"], overrides=gold) or {}
    faits, ecarts = [], []
    for side, nom in (("own", "UBB"), ("adverse", "Adversaire")):
        rows = (z.get(side) or {}).get("rows") or []
        src = data.get(side) or {}
        bloc, probleme = {}, None
        for h in (1, 2):
            site = [r for r in rows if r.get("half") == h]
            rap = src.get(f"h{h}") or []
            if len(site) != len(rap):
                probleme = f"{nom}, mi-temps {h} : {len(site)} entrées dans le XML contre {len(rap)} dans le rapport"
                break
            for i, (r, x) in enumerate(zip(site, rap), 1):
                attendu = _ZG_RESULT_ALIAS.get(x.get("resultat"), x.get("resultat"))
                if attendu and r.get("choice") != attendu:
                    probleme = f"{nom}, mi-temps {h}, ligne {i} : résultat {r.get('choice')} dans le XML, {x.get('resultat')} dans le rapport"
                    break
                bloc[r["key"]] = x.get("origine") or ""
            if probleme:
                break
        if probleme:
            ecarts.append(probleme)
            continue
        n = 0
        for key, origine in bloc.items():
            entry = gold.setdefault(side, {}).setdefault(key, {})
            if origine and not entry.get("origine"):
                entry["origine"] = origine.strip()[:60].upper()
                n += 1
        faits.append(f"{nom} : {n} origine(s)")
    if faits:
        db = get_db()
        db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
        db.commit()
    return jsonify({"ok": bool(faits), "importes": faits, "ecarts": ecarts})


@app.route("/match/<int:match_id>/zone-gold/entree", methods=["POST"])
@admin_required
def match_zone_gold_entry(match_id):
    """Saisie à la main de la façon d'entrer dans les 22m (texte libre) pour une entrée en
    zone Gold. Le résultat, lui, vient du XML."""
    match = _get_match_or_404(match_id)
    payload = request.get_json(silent=True) or {}
    side = payload.get("side")
    key = str(payload.get("key") or "")
    if side not in ("own", "adverse") or not key:
        abort(400)
    manual = match.get("manual_stats") or {}
    gold = manual.setdefault("zone_gold", {})
    entry = gold.setdefault(side, {}).setdefault(key, {})
    if "origine" in payload:
        entry["origine"] = (str(payload["origine"] or "").strip()[:60]) or ""
    db = get_db()
    db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
    db.commit()
    zone_gold = compute_zone_gold_log(match["instances"], overrides=gold)
    return jsonify({"ok": True, "summary": _gold_summary_fmt(zone_gold)})


@app.route("/match/<int:match_id>/notes")
def match_notes(match_id):
    """Notes des joueurs sur ce seul match (même barème et mêmes règles que les notes de
    saison : minutes saisies dans Composition, 30 min minimum)."""
    match = _get_match_or_404(match_id)
    if _no_instances_guard(match):
        flash("Ce match a été importé avant la mise à jour détaillée par secteur : réimporte le fichier XML pour voir cette page.", "error")
        return redirect(url_for("match_detail", match_id=match_id))
    joueurs = _notes_saison_calc([match])
    groupes = []
    for p in bareme.POSTES:
        lst = [j for j in joueurs if j["poste"] == p]
        if lst:
            notes = [(j["note"], j["minutes"]) for j in lst if j["note"] is not None]
            tm = sum(m for _n, m in notes)
            moy = round(sum(n * m for n, m in notes) / tm, 1) if tm else None
            for j in lst:
                j["ecart"] = round(j["note"] - moy, 1) if (moy is not None and j["note"] is not None) else None
            groupes.append({"poste": p, "joueurs": lst, "moyenne": moy})
    approx = [_joueur_nom_affiche(j["name"]) for j in joueurs if j.get("approx")]
    return render_template("match_notes.html", match=match, groupes=groupes, approx=approx, libelles=PROFIL_LIBELLE,
                           min_minutes=bareme.MIN_MINUTES, malus=bareme.MALUS, display_name=_joueur_nom_affiche,
                           assets=_review_assets(match))


@app.route("/match/<int:match_id>/discipline")
def match_discipline(match_id):
    """Page "DISCIPLINE" du rapport vidéo : fautes par joueur, par période, par
    catégorie, et suivi des fautes match après match sur la saison."""
    match = _get_match_or_404(match_id)
    if _no_instances_guard(match):
        flash("Ce match a été importé avant la mise à jour détaillée par secteur : "
              "réimporte le fichier XML pour voir cette page.", "error")
        return redirect(url_for("match_detail", match_id=match_id))
    data = compute_discipline(match["instances"], match.get("row_order"),
                              match.get("player_match_stats"), match.get("composition"),
                              (match.get("manual_stats") or {}).get("discipline"))
    # Suivi saison : chaque match importé, dans l'ordre chronologique, jusqu'à celui-ci.
    db = get_db()
    suivi = []
    for row in db.execute("SELECT id, opponent, match_date, created_at, instances_json FROM matches "
                          "WHERE COALESCE(match_type, 'championnat') <> 'amical' OR id = %s "
                          "ORDER BY COALESCE(match_date, created_at), id", (match_id,)).fetchall():
        counts = compute_team_discipline_counts(json.loads(row["instances_json"] or "[]"))
        if counts:
            opp = row["opponent"] or "?"
            words = opp.split()
            short = opp if len(opp) <= 5 else ("".join(w[0] for w in words) if len(words) > 1 else opp[:3])
            suivi.append({"id": row["id"], "opponent": opp, "short": short.upper(), "own": counts["own"],
                          "adverse": counts["adverse"], "crest": _club_crest_url(row["opponent"]),
                          "current": row["id"] == match_id})
        if row["id"] == match_id:
            break
    return render_template("match_discipline.html", match=match, data=data, suivi=suivi,
                           assets=_review_assets(match))


@app.route("/match/<int:match_id>/discipline/saisie", methods=["POST"])
@admin_required
def match_discipline_save(match_id):
    """Saisie à la main sur la page Discipline : pour un joueur, son nombre de fautes,
    la raison et le carton ; pour une catégorie (Attack / Defence / Set Piece / Other),
    son nombre de fautes et le détail des raisons. Renvoie les totaux recalculés."""
    match = _get_match_or_404(match_id)
    payload = request.get_json(silent=True) or {}
    kind, key, field = payload.get("kind"), str(payload.get("key") or ""), payload.get("field")
    value = payload.get("value")
    manual = match.get("manual_stats") or {}
    disc = manual.setdefault("discipline", {})
    if kind == "player" and key and field in ("fautes", "raison", "carton", "groupe", "split"):
        entry = disc.setdefault("players", {}).setdefault(key, {})
    elif kind == "category" and key in ("Attack", "Defence", "Set Piece", "Other") and field in ("count", "reasons"):
        entry = disc.setdefault("categories", {}).setdefault(key, {})
    else:
        abort(400)
    if field in ("fautes", "count") and field != "split":
        try:
            # Case vidée = 0 faute (c'est ainsi qu'elle s'affiche), pas « valeur du XML ».
            entry[field] = max(0, int(value)) if str(value).strip() != "" else 0
        except (TypeError, ValueError):
            abort(400)
        if entry[field] is None:
            entry.pop(field)
    elif field == "split":
        # Fautes du joueur par type : {off, def, autre} (« autre » = colonne Conquête de la diapo). Le total
        # du joueur est leur somme ; la saisie d'un total seul (champ « fautes ») n'est plus utilisée.
        if not isinstance(value, dict):
            abort(400)
        try:
            entry["split"] = {k: max(0, min(20, int(value.get(k) or 0))) for k in ("off", "def", "autre")}
        except (TypeError, ValueError):
            abort(400)
        entry.pop("fautes", None)
    elif field == "carton":
        entry[field] = value if value in ("", "J", "R") else ""
    elif field == "groupe":
        entry[field] = value if value in ("avants", "3/4") else ""
    else:
        entry[field] = str(value or "")[:500]
    db = get_db()
    db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
    db.commit()
    data = compute_discipline(match["instances"], match.get("row_order"), match.get("player_match_stats"),
                              match.get("composition"), disc)
    return jsonify({"ok": True, "avants": data["avants"], "trois_quarts": data["trois_quarts"],
                    "equipe": data["joueurs_total"],
                    "categories": {c["label"]: c["count"] for c in data["categories"]}})


@app.route("/match/<int:match_id>/touches")
def match_touches(match_id):
    """Page "TOUCHES" du rapport vidéo : nos lancers dans l'ordre et leur évolution."""
    match = _get_match_or_404(match_id)
    if _no_instances_guard(match):
        flash("Ce match a été importé avant la mise à jour détaillée par secteur : "
              "réimporte le fichier XML pour voir cette page.", "error")
        return redirect(url_for("match_detail", match_id=match_id))
    data = compute_touches_page(match["instances"], (match.get("manual_stats") or {}).get("touches"))
    ruck_rows = (compute_player_ruck_table(match["instances"]) or {}).get("rows") or []

    def _classement(ok, ko):
        lst = []
        for r in ruck_rows:
            n_ok, n_ko = _v(r, ok), _v(r, ko)
            if n_ok + n_ko:
                lst.append({"name": _joueur_nom_affiche(r["name"]), "ok": n_ok, "ko": n_ko, "tot": n_ok + n_ko,
                            "pct": round(100 * n_ok / (n_ok + n_ko))})
        return sorted(lst, key=lambda x: (-x["tot"], -x["pct"], x["name"]))
    lanceurs = _classement("lancer_gagne", "lancer_perdu")
    sauteurs = _classement("sauteur_plus", "sauteur_moins")
    # Mise en page « tableaux lanceurs / sauteurs + courbe en bas » sur tous les matchs (avant : Pau seulement).
    nouvelle_page = True
    return render_template("match_touches.html", match=match, data=data, assets=_review_assets(match),
                           lanceurs=lanceurs, sauteurs=sauteurs, nouvelle_page=nouvelle_page,
                           imports=[(k, v.get("label") or k) for k, v in _touches_imports().items()])


@app.route("/match/<int:match_id>/touches/saisie", methods=["POST"])
@admin_required
def match_touches_save(match_id):
    """Saisie à la main sur la page Touches : lancement (texte), lancer et annonce
    validés ou non (« ok » / « ko » / vide)."""
    match = _get_match_or_404(match_id)
    payload = request.get_json(silent=True) or {}
    key, field, value = str(payload.get("key") or ""), payload.get("field"), payload.get("value")
    if not key or field not in ("lancement", "lance", "annonce"):
        abort(400)
    manual = match.get("manual_stats") or {}
    entry = manual.setdefault("touches", {}).setdefault(key, {})
    if field == "lancement":
        entry[field] = str(value or "").strip()[:30]
    else:
        entry[field] = value if value in ("ok", "ko") else ""
    db = get_db()
    db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
    db.commit()
    data = compute_touches_page(match["instances"], manual["touches"])
    return jsonify({"ok": True, "rows": [{"key": r["key"], "cause": r["cause"]} for r in data["rows"]]})


TOUCHES_IMPORT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "touches_import")


def _touches_imports():
    """Tableaux de touches déjà saisis ailleurs (fichiers data/touches_import/*.json) : {clé: contenu}."""
    out = {}
    try:
        for fn in sorted(os.listdir(TOUCHES_IMPORT_DIR)):
            if fn.endswith(".json"):
                with open(os.path.join(TOUCHES_IMPORT_DIR, fn), encoding="utf-8") as f:
                    out[fn[:-5]] = json.load(f)
    except (OSError, ValueError):
        pass
    return out


@app.route("/match/<int:match_id>/touches/importer", methods=["POST"])
@admin_required
def match_touches_import(match_id):
    """Reprend un tableau de touches déjà saisi (lancement / zone, lancé, annonce) : la touche n°N du
    tableau est rattachée à la Nème touche du XML. QB et résultat restent lus dans le XML ; ceux du
    tableau ne servent qu'à repérer un décalage. Refuse d'écraser une saisie en cours."""
    match = _get_match_or_404(match_id)
    payload = request.get_json(silent=True) or {}
    data = _touches_imports().get(str(payload.get("cle") or ""))
    if not data:
        return jsonify({"ok": False, "erreur": "Tableau introuvable."}), 404
    manual = match.get("manual_stats") or {}
    page = compute_touches_page(match["instances"], manual.get("touches"))
    if not page:
        return jsonify({"ok": False, "erreur": "Ce match n'a aucune touche taguée."}), 422
    saisies = data.get("touches") or []
    if len(saisies) != page["total"]:
        return jsonify({"ok": False, "erreur": f"Le tableau a {len(saisies)} touches, ce match en a {page['total']} "
                        "dans le XML : import annulé."}), 422
    deja = any(r["lance"] or r["annonce"] for r in page["rows"])
    if deja and not payload.get("remplacer"):
        return jsonify({"ok": False, "erreur": "Ce match a déjà des touches saisies."}), 409
    ecarts = []
    touches = manual.setdefault("touches", {})
    for row, t in zip(page["rows"], saisies):
        for champ in ("qb", "resultat"):
            if t.get(champ) is not None and row[champ] is not None and bool(t[champ]) != bool(row[champ]):
                ecarts.append(f"n°{row['num']} {champ}")
        if t.get("zone") and row.get("zone") and t["zone"].upper() != row["zone"]:
            ecarts.append(f"n°{row['num']} zone ({t['zone']} dans le tableau, {row['zone']} dans le XML)")
        ancien = touches.get(row["key"]) or {}
        # « lancement » absent du fichier (tableau avec une colonne Zone) : on garde celui déjà saisi.
        lancement = str(t["lancement"])[:30] if "lancement" in t else (ancien.get("lancement") or "")
        touches[row["key"]] = {"lancement": lancement,
                               "lance": t.get("lance") if t.get("lance") in ("ok", "ko") else "",
                               "annonce": t.get("annonce") if t.get("annonce") in ("ok", "ko") else ""}
    db = get_db()
    db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
    db.commit()
    return jsonify({"ok": True, "total": len(saisies), "ecarts": ecarts})


# ---- Tirs au but (page « TIRS AU BUT », match et saison) ------------------------------------
# Saisie à la main : on clique la case du terrain d'où le tir est pris (5 couloirs en largeur, une ligne
# tous les 10 m depuis la ligne d'en-but adverse), puis type (pénalité / transformation), buteur, réussi ou non.
TIRS_TYPES = (("P", "Pénalité"), ("T", "Transformation"))
TIRS_LIGNES = ("0-10 m", "10-20 m", "20-30 m", "30-40 m", "40-50 m", "50 m et +")
TIRS_COULOIRS = 5


def _tirs_saisis(manual):
    """Tirs enregistrés d'un match : [{id, x, y, col, row, type, player, ok}]. x (0-1, de gauche à droite en
    regardant les perches adverses) et y (0-1, de la ligne d'en-but adverse à 60 m) donnent la position exacte
    cliquée sur le terrain ; col (0-4) et row (0-5, tranches de 10 m) en sont déduits. Un tir ancien sans x/y
    est placé au centre de sa case."""
    out = []
    nl = len(TIRS_LIGNES)
    for t in ((manual or {}).get("tirs") or []):
        try:
            if t.get("type") not in ("P", "T"):
                continue
            if t.get("x") is not None and t.get("y") is not None:
                x, y = min(1.0, max(0.0, float(t["x"]))), min(1.0, max(0.0, float(t["y"])))
                col, row = min(TIRS_COULOIRS - 1, int(x * TIRS_COULOIRS)), min(nl - 1, int(y * nl))
            else:
                col, row = int(t.get("col")), int(t.get("row"))
                if not (0 <= col < TIRS_COULOIRS and 0 <= row < nl):
                    continue
                x, y = (col + 0.5) / TIRS_COULOIRS, (row + 0.5) / nl
            out.append({"id": str(t.get("id") or "")[:24], "x": round(x, 4), "y": round(y, 4), "col": col, "row": row,
                        "type": t["type"], "player": str(t.get("player") or "")[:60], "ok": bool(t.get("ok"))})
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def _tirs_xml(instances):
    """Tirs de notre équipe codés dans le XML (Pénalité / Transfo / drop) : sert à repérer ceux qui restent à saisir."""
    try:
        evs = [e for e in _scoring_events(instances, _detect_adverse_token(instances)) if e["side"] == "own"]
    except Exception:
        return None
    out = {}
    for k, lab in (("penalties", "pen"), ("conversions", "conv")):
        sel = [e for e in evs if e["kind"] == k]
        out[lab] = {"total": len(sel), "ok": sum(1 for e in sel if e["points"] > 0)}
    return out


@app.route("/match/<int:match_id>/tirs")
def match_tirs(match_id):
    match = _get_match_or_404(match_id)
    comp = [n for n in (match.get("composition") or [])[:23]]
    # Propositions : les 3/4 (9 à 15) et les remplaçants 20, 21 et 22 (pas le 23), comme pour le jeu au pied.
    joueurs = [{"nom": n, "numero": i + 1} for i, n in enumerate(comp) if n and (8 <= i <= 14 or 19 <= i <= 21)]
    deja = {j["nom"] for j in joueurs}
    # Composition absente : on propose les joueurs de la feuille de match ; dans tous les cas, ceux déjà saisis.
    autres = [] if any(comp) else list(match.get("row_order") or []) + list((match.get("player_match_stats") or {}).keys())
    for n in autres + [t["player"] for t in _tirs_saisis(match.get("manual_stats")) if t["player"]]:
        if n and n not in deja:
            deja.add(n)
            joueurs.append({"nom": n, "numero": "·"})
    tirs = _tirs_saisis(match.get("manual_stats"))
    return render_template("match_tirs.html", match=match, tirs=tirs, joueurs=joueurs, types=TIRS_TYPES,
                           lignes=TIRS_LIGNES, xml=_tirs_xml(match["instances"]) if match.get("instances") else None,
                           assets=_review_assets(match), editable=bool(session.get("is_admin")))


@app.route("/match/<int:match_id>/tirs/saisie", methods=["POST"])
@admin_required
def match_tirs_save(match_id):
    """Enregistre la liste complète des tirs (la page renvoie tout à chaque ajout, changement ou suppression)."""
    match = _get_match_or_404(match_id)
    payload = request.get_json(silent=True) or {}
    manual = match.get("manual_stats") or {}
    manual["tirs"] = _tirs_saisis({"tirs": (payload.get("tirs") or [])[:300]})
    db = get_db()
    db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
    db.commit()
    return jsonify({"ok": True, "total": len(manual["tirs"])})


@app.route("/season/tirs")
def season_tirs():
    selected, ctx = _season_common("tirs")
    tous, par_match = [], []
    for m in selected:
        tirs = _tirs_saisis(m.get("manual_stats"))
        tous += tirs
        pen = [t for t in tirs if t["type"] == "P"]
        con = [t for t in tirs if t["type"] == "T"]
        par_match.append({"id": m["id"], "date": m.get("match_date"), "opponent": m.get("opponent") or "?",
                          "pen": len(pen), "pen_ok": sum(t["ok"] for t in pen),
                          "con": len(con), "con_ok": sum(t["ok"] for t in con),
                          "xml": _tirs_xml(m["instances"]) if m.get("instances") else None})
    return render_template("season_tirs.html", tirs=tous, par_match=par_match, types=TIRS_TYPES,
                           lignes=TIRS_LIGNES, **ctx)


# ---- Coup d'envoi (page « COUP D'ENVOI », match et saison) ---------------------------------
# Même principe que les tirs au but : on clique l'endroit où le ballon retombe (moitié adverse, 5 couloirs, tranches
# de 10 m depuis leur ligne d'en-but), puis le botteur et le résultat (+ / = / −, comme dans le codage Sportscode).
CE_RESULTATS = (("+", "+"), ("=", "="), ("-", "−"))


def _ce_saisis(manual):
    """Coups d'envoi saisis : [{id, x, y, col, row, player, res}] (res = '+', '=' ou '-')."""
    out = []
    nl = len(TIRS_LIGNES)
    for t in ((manual or {}).get("ce_map") or []):
        try:
            res = t.get("res")
            if res not in ("+", "=", "-"):
                continue
            x, y = min(1.0, max(0.0, float(t["x"]))), min(1.0, max(0.0, float(t["y"])))
            if t.get("x1") is not None and t.get("y1") is not None:
                x1, y1 = min(1.0, max(0.0, float(t["x1"]))), min(1.0, max(0.0, float(t["y1"])))
            else:  # anciens points : départ sur la ligne médiane, à gauche / au centre / à droite
                x1, y1 = {"G": 0.25, "D": 0.75}.get(t.get("dep"), 0.5), 500 / 600
            x1, y1 = round(x1, 4), round(y1, 4)
            try:  # temps de suspension du ballon, en secondes (saisi à la main : le XML n'a pas cette durée)
                susp = float(str(t.get("susp")).replace(",", "."))
                susp = round(susp, 1) if 0 < susp <= 20 else None
            except (TypeError, ValueError):
                susp = None
            out.append({"id": str(t.get("id") or "")[:24], "x": round(x, 4), "y": round(y, 4),
                        "col": min(TIRS_COULOIRS - 1, int(x * TIRS_COULOIRS)), "row": min(nl - 1, int(y * nl)),
                        "player": str(t.get("player") or "")[:60], "res": res,
                        "x1": x1, "y1": y1, "susp": susp})
        except (TypeError, ValueError, KeyError, AttributeError):
            continue
    return out


def _ce_xml(instances):
    """Coups d'envoi UBB codés dans le XML (code « UBB CE ») : pour contrôler ce qui reste à saisir."""
    return sum(1 for i in instances or [] if _normalize_tag(i.get("code_raw")) == "UBB CE")


@app.route("/match/<int:match_id>/coup-envoi")
def match_ce(match_id):
    match = _get_match_or_404(match_id)
    comp = [n for n in (match.get("composition") or [])[:23]]
    joueurs = [{"nom": n, "numero": i + 1} for i, n in enumerate(comp) if n and (8 <= i <= 14 or 19 <= i <= 21)]
    deja = {j["nom"] for j in joueurs}
    autres = [] if any(comp) else list(match.get("row_order") or []) + list((match.get("player_match_stats") or {}).keys())
    ce = _ce_saisis(match.get("manual_stats"))
    for n in autres + [t["player"] for t in ce if t["player"]]:
        if n and n not in deja:
            deja.add(n)
            joueurs.append({"nom": n, "numero": "·"})
    return render_template("match_ce.html", match=match, ce=ce, joueurs=joueurs, lignes=TIRS_LIGNES,
                           xml_total=_ce_xml(match.get("instances")), assets=_review_assets(match),
                           editable=bool(session.get("is_admin")))


@app.route("/match/<int:match_id>/coup-envoi/saisie", methods=["POST"])
@admin_required
def match_ce_save(match_id):
    match = _get_match_or_404(match_id)
    payload = request.get_json(silent=True) or {}
    manual = match.get("manual_stats") or {}
    manual["ce_map"] = _ce_saisis({"ce_map": (payload.get("ce") or [])[:300]})
    db = get_db()
    db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
    db.commit()
    return jsonify({"ok": True, "total": len(manual["ce_map"])})


@app.route("/season/coup-envoi")
def season_ce():
    selected, ctx = _season_common("ce")
    tous = []
    for m in selected:
        tous += _ce_saisis(m.get("manual_stats"))
    return render_template("season_ce.html", ce=tous, lignes=TIRS_LIGNES, **ctx)


# ---- Jeu au pied (page « JEU AU PIED », match et saison) -------------------------------------
# Saisie à la main : un clic sur le point de départ, un clic sur le point d'arrivée -> une flèche ; puis le type de
# jeu au pied et le joueur. Positions normalisées : x 0-1 (gauche -> droite en regardant l'en-but adverse),
# y 0-1 de l'en-but adverse (0) à notre en-but (1), en-buts compris.
JAP_TYPES = (
    ("PRE", "Pression", "#d9574a"), ("LON", "Long", "#2f6fb5"), ("RAS", "Rasant", "#8a5cc2"),
    ("DES", "Par-dessus", "#f2b134"), ("5022", "50/22", "#00a3a3"), ("DIA", "Diagonale", "#e8579a"),
    ("DIR", "Direct en touche", "#7a4a2a"), ("CTR", "Contré", "#1b1b1b"), ("AUT", "Autres", "#9aa0a6"),
)


def _jap_saisis(manual):
    """Jeux au pied enregistrés d'un match : [{id, x1, y1, x2, y2, type, player, sec}] (sec = temps de suspension en secondes, optionnel)."""
    codes = {c for c, _l, _k in JAP_TYPES}
    out = []
    for t in ((manual or {}).get("jap") or []):
        try:
            if t.get("type") not in codes:
                continue
            f = {k: round(min(1.0, max(0.0, float(t[k]))), 4) for k in ("x1", "y1", "x2", "y2")}
            try:
                sec = round(min(15.0, max(0.0, float(t.get("sec")))), 1)
            except (TypeError, ValueError):
                sec = None
            res = t.get("res") if (t["type"] == "PRE" and t.get("res") in ("REC", "CON", "PER")) else None
            out.append({"id": str(t.get("id") or "")[:24], **f, "type": t["type"], "player": str(t.get("player") or "")[:60], "sec": sec, "res": res,
                        "mt": 2 if str(t.get("mt")) == "2" else 1})
        except (TypeError, ValueError, KeyError, AttributeError):
            continue
    return out


def _jap_xml_total(instances):
    return sum(1 for i in instances or [] if _normalize_tag(i.get("code_raw")) == "UBB JEU AU PIED")


@app.route("/match/<int:match_id>/jeu-au-pied")
def match_jap(match_id):
    match = _get_match_or_404(match_id)
    # Propositions : les 3/4 (9 à 15) et les remplaçants 20, 21 et 22 (pas le 23) + « Autres » ; la saisie libre reste possible.
    comp = (match.get("composition") or [])[:23]
    joueurs = [{"nom": n, "numero": i + 1} for i, n in enumerate(comp) if n and (8 <= i <= 14 or 19 <= i <= 21)]
    deja = {j["nom"] for j in joueurs}
    jap = _jap_saisis(match.get("manual_stats"))
    for n in [t["player"] for t in jap if t["player"]] + ["Autres"]:
        if n and n not in deja:
            deja.add(n)
            joueurs.append({"nom": n, "numero": "·"})
    return render_template("match_jap.html", match=match, jap=jap, joueurs=joueurs, types=JAP_TYPES,
                           xml_total=_jap_xml_total(match.get("instances")), assets=_review_assets(match),
                           editable=bool(session.get("is_admin")))


@app.route("/match/<int:match_id>/jeu-au-pied/saisie", methods=["POST"])
@admin_required
def match_jap_save(match_id):
    match = _get_match_or_404(match_id)
    payload = request.get_json(silent=True) or {}
    manual = match.get("manual_stats") or {}
    manual["jap"] = _jap_saisis({"jap": (payload.get("jap") or [])[:400]})
    db = get_db()
    db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
    db.commit()
    return jsonify({"ok": True, "total": len(manual["jap"])})


@app.route("/season/jeu-au-pied")
def season_jap():
    selected, ctx = _season_common("jap")
    tous, par_match = [], []
    for m in selected:
        jap = _jap_saisis(m.get("manual_stats"))
        for t in jap:
            t["match"] = m.get("opponent") or "?"
        tous += jap
        par_match.append({"id": m["id"], "date": m.get("match_date"), "opponent": m.get("opponent") or "?",
                          "pre_rec": sum(1 for t in jap if t["type"] == "PRE" and t.get("res") == "REC"),
                          "pre_res": sum(1 for t in jap if t["type"] == "PRE" and t.get("res")),
                          "saisis": len(jap), "xml": _jap_xml_total(m.get("instances")),
                          "types": {c: sum(1 for t in jap if t["type"] == c) for c, _l, _k in JAP_TYPES}})
    def _long(t):
        return ((t["x2"] - t["x1"]) * 65) ** 2 + ((t["y2"] - t["y1"]) * 110) ** 2

    def _bilan(lst):
        n = len(lst)
        return {"total": n,
                "types": {c: sum(1 for t in lst if t["type"] == c) for c, _l, _k in JAP_TYPES},
                "longueur": round(sum(_long(t) ** 0.5 for t in lst) / n) if n else None,
                "gain": round(sum(0 if t["type"] == "DIR" else (t["y1"] - t["y2"]) * 110 for t in lst) / n) if n else None,
                "gain_tot": round(sum(0 if t["type"] == "DIR" else (t["y1"] - t["y2"]) * 110 for t in lst)),
                "rec": sum(1 for t in lst if t.get("res") == "REC"), "res_n": sum(1 for t in lst if t.get("res")),
                "susp": (round(sum(t["sec"] for t in lst if t.get("sec") is not None) / len([t for t in lst if t.get("sec") is not None]), 1)
                         if any(t.get("sec") is not None for t in lst) else None)}
    groupes = {}
    for t in tous:
        groupes.setdefault(t.get("player") or "Non précisé", []).append(t)
    def _lignes(lst):
        out = []
        for c, lab, col in JAP_TYPES:
            li = [t for t in lst if t["type"] == c]
            if li:
                b = _bilan(li)
                out.append({"label": lab, "couleur": col, "nb": b["total"], "longueur": b["longueur"], "gain": b["gain"], "gain_tot": b["gain_tot"], "susp": b["susp"], "rec": b["rec"], "res_n": b["res_n"]})
        return out
    joueurs = sorted(({"nom": k, "lignes": _lignes(v), **_bilan(v)} for k, v in groupes.items()), key=lambda r: (-r["total"], r["nom"]))
    equipe = _lignes(tous)
    # Lecture « décision » : par type, pression (récupéré / contesté / perdu), matrice joueurs x types, évolution
    def _vue(lst):
        """Bilan d'un ensemble de jeux au pied (l'équipe, ou un joueur, ou une mi-temps) : total, détail par
        type et jeu au pied de pression. Sert à l'affichage par défaut et au filtre « Joueur » de la page."""
        b = _bilan(lst)
        types = []
        for c, lab, col in JAP_TYPES:
            li = [t for t in lst if t["type"] == c]
            if li:
                bt = _bilan(li)
                types.append({"code": c, "label": lab, "couleur": col, "nb": bt["total"], "longueur": bt["longueur"], "gain": bt["gain"]})
        pression = [t for t in lst if t["type"] == "PRE"]
        pres = {"nb": len(pression), "rec": sum(1 for t in pression if t.get("res") == "REC"),
                "con": sum(1 for t in pression if t.get("res") == "CON"), "per": sum(1 for t in pression if t.get("res") == "PER")}
        pres["n"] = pres["rec"] + pres["con"] + pres["per"]
        pres["pct"] = round(pres["rec"] / pres["n"] * 100) if pres["n"] else None
        pres["susp"] = _bilan(pression)["susp"] if pression else None
        return {"total": b["total"], "longueur": b["longueur"], "gain": b["gain"], "types": types, "pres": pres}

    # Une vue par joueur et par mi-temps (clé « joueur|mi-temps », vide = tous) : choisir un joueur dans le filtre
    # remplace le bilan de l'équipe par le sien, avec exactement les mêmes calculs.
    vues = {}
    for nom, lst in [("", tous)] + sorted(groupes.items()):
        for mt in ("", "1", "2"):
            vues[f"{nom}|{mt}"] = _vue([t for t in lst if not mt or str(t.get("mt") or 1) == mt])
    vue = vues["|"]
    par_type, pres = vue["types"], vue["pres"]
    for j in joueurs:
        pj = [t for t in groupes.get(j["nom"], []) if t["type"] == "PRE" and t.get("res")]
        j["par_type"] = {c: sum(1 for t in groupes.get(j["nom"], []) if t["type"] == c) for c, _l, _k in JAP_TYPES}
        j["pre_pct"] = round(sum(1 for t in pj if t["res"] == "REC") / len(pj) * 100) if pj else None
    totaux_type = {c: sum(1 for t in tous if t["type"] == c) for c, _l, _k in JAP_TYPES}
    for r in par_match:
        r["pre_pct"] = round(r["pre_rec"] / r["pre_res"] * 100) if r["pre_res"] else None
    return render_template("season_jap.html", jap=tous, par_match=par_match, types=JAP_TYPES,
                           joueurs=joueurs, bilan=_bilan(tous), equipe=equipe, par_type=par_type, pres=pres,
                           vue=vue, vues=vues, totaux_type=totaux_type, **ctx)


@app.route("/match/<int:match_id>/melees")
def match_melees(match_id):
    """Page « Mêlées » d'un match : nos mêlées et celles de l'adversaire, résultat, TQB, rejouées
    et pénalités rattachées."""
    match = _get_match_or_404(match_id)
    if _no_instances_guard(match):
        flash("Ce match a été importé avant la mise à jour détaillée par secteur : réimporte le fichier XML pour voir cette page.", "error")
        return redirect(url_for("match_detail", match_id=match_id))
    return render_template("match_melees.html", match=match, data=compute_melees_page(match["instances"]),
                           assets=_review_assets(match))


@app.route("/season/melees")
def season_melees():
    selected, ctx = _season_common("melees")
    rows, cumul = [], {c: {k: 0 for k in ("jouees", "gagnees", "perdues", "rejouees", "tqb_plus", "tqb_moins",
                                          "pen_pour", "pen_contre")} for c in ("off", "def")}
    sans_conquete = []
    for m in selected:
        d = compute_melees_page(m["instances"])
        if not d:
            continue
        if not d["conquete_taguee"]:
            sans_conquete.append(m.get("opponent") or "?")
        rows.append({"id": m["id"], "date": m.get("match_date"), "opponent": m.get("opponent") or "?",
                     "off": d["off"], "def": d["def"], "total": d["total"]})
        for c in ("off", "def"):
            for k in cumul[c]:
                cumul[c][k] += d[c][k]
    for c in ("off", "def"):
        st = cumul[c]
        dec = st["gagnees"] + st["perdues"]
        st["decidees"] = dec
        st["pct"] = round(100 * st["gagnees"] / dec, 1) if dec else None
        tq = st["tqb_plus"] + st["tqb_moins"]
        st["tqb_total"] = tq
        st["tqb_pct"] = round(100 * st["tqb_plus"] / tq, 1) if tq else None
        st["par_match"] = round(st["jouees"] / len(rows), 1) if rows else 0
    return render_template("season_melees.html", rows=rows, cumul=cumul, fmt=_avg_fmt,
                           sans_conquete=sans_conquete, **ctx)


@app.route("/match/<int:match_id>/presentation")
def match_presentation(match_id):
    """Première page du rapport : le score, les deux blasons et les marqueurs (essais, pénalités, drops, transformations)."""
    match = _get_match_or_404(match_id)
    try:
        own, adv, *_ = _resolve_match_score(match)
    except Exception:
        own = adv = None
    marqueurs = {"own": None, "adverse": None}
    if match.get("instances"):
        try:
            tl = compute_score_timeline(match["instances"])
        except Exception:
            tl = None
        if tl and tl["events"]:
            tous = _parser._scoring_events(match["instances"], _parser._detect_adverse_token(match["instances"]))
            def _botteurs(evts):
                """Réussis/tentés par botteur (UBB seulement ; l'adversaire n'est pas tagué joueur par joueur)."""
                par = {}
                for e in evts:
                    nom = _parser._scorer_name(match["instances"], e)
                    if not nom:
                        return []
                    r = par.setdefault(nom, [0, 0]); r[1] += 1; r[0] += 1 if e["points"] else 0
                return [{"nom": _joueur_nom_affiche(n), "ok": v[0], "tot": v[1]} for n, v in par.items()]
            for side in ("own", "adverse"):
                evs = [e for e in tl["events"] if e["side"] == side]
                item = lambda e: {"minute": int(e["minute"]) + 1 if e["minute"] % 1 else int(e["minute"]),
                                  "joueur": _joueur_nom_affiche(e["joueur"]) if e.get("joueur") else None}
                # La courbe de score ignore les tirs manqués : les transformations tentées se lisent
                # donc dans les événements de score complets (points = 0 pour un tir raté).
                transfos = [e for e in tous if e["side"] == side and e["kind"] == "conversions"]
                marqueurs[side] = {
                    "essais": [item(e) for e in evs if e["kind"] == "tries" and e["points"]],
                    "penalites": [item(e) for e in evs if e["kind"] == "penalties" and e["points"]],
                    "drops": [item(e) for e in evs if e["kind"] == "drops" and e["points"]],
                    "transfos": (sum(1 for e in transfos if e["points"]), len(transfos)),
                    # tentées au but (réussies / tentées), manquées comprises
                    "pen_tent": sum(1 for e in tous if e["side"] == side and e["kind"] == "penalties"),
                    "transfo_bot": _botteurs(transfos), "pen_bot": _botteurs([e for e in tous if e["side"] == side and e["kind"] == "penalties"]),
                    "drop_tent": sum(1 for e in tous if e["side"] == side and e["kind"] == "drops"),
                }
    # Cartons : codés dans le XML (joueur + minute), complétés par ceux saisis à la main sur la page Discipline / Composition.
    cartons = {"own": [], "adverse": []}
    if match.get("instances"):
        try:
            for c in _parser.compute_cartons(match["instances"]):
                cartons[c["side"]].append({"couleur": c["couleur"], "minute": int(c["minute"]) + 1,
                                           "joueur": _joueur_nom_affiche(c["joueur"]) if c["joueur"] else None})
            deja = {_parser._normalize_tag(c["joueur"]) for c in cartons["own"] if c["joueur"]}
            dis = compute_discipline(match["instances"], match.get("row_order"), match.get("player_match_stats"),
                                     match.get("composition"), (match.get("manual_stats") or {}).get("discipline"))
            for r in dis.get("rows") or []:
                nom = r.get("name") or ""
                if r.get("carton") in ("J", "R") and nom and not any(
                        _parser._normalize_tag(nom) in d_ or d_ in _parser._normalize_tag(nom) for d_ in deja):
                    cartons["own"].append({"couleur": r["carton"], "minute": None, "joueur": _joueur_nom_affiche(nom)})
        except Exception:
            pass
    d = match.get("match_date")
    date_txt = d.strftime("%d/%m/%Y") if hasattr(d, "strftime") else (f"{str(d)[8:10]}/{str(d)[5:7]}/{str(d)[0:4]}" if d else "")
    return render_template("match_presentation.html", match=match, own=own, adverse=adv, marqueurs=marqueurs, cartons=cartons,
                           assets=_review_assets(match), date_txt=date_txt)


@app.route("/match/<int:match_id>/csc")
def match_csc(match_id):
    """Page "CSC" du rapport vidéo : Chasseur, Sniper, Combattant."""
    match = _get_match_or_404(match_id)
    if _no_instances_guard(match):
        flash("Ce match a été importé avant la mise à jour détaillée par secteur : "
              "réimporte le fichier XML pour voir cette page.", "error")
        return redirect(url_for("match_detail", match_id=match_id))
    return render_template("match_csc.html", match=match,
                           data=compute_csc(match["instances"]))


@app.route("/match/<int:match_id>/score/manual", methods=["POST"])
@admin_required
def match_score_manual(match_id):
    match = _get_match_or_404(match_id)
    manual = match.get("manual_stats") or {}
    def _to_int(raw):
        raw = (raw or "").strip()
        if raw == "":
            return None
        try:
            return int(raw)
        except ValueError:
            return None
    manual["score_own_manual"] = _to_int(request.form.get("score_own_manual"))
    manual["score_adverse_manual"] = _to_int(request.form.get("score_adverse_manual"))
    # Détail du score saisi à la main : la nouvelle convention de tagging ne permet
    # pas de distinguer une transformation réussie d'une manquée (idem pénalités et
    # drops), donc le staff les renseigne directement. Les essais, eux, restent
    # comptés automatiquement (voir compute_new_convention_tries).
    for side in ("own", "adverse"):
        for kind in ("conversions", "penalties", "drops"):
            for suffix in ("", "_att"):
                field = f"{kind}{suffix}_{side}_manual"
                manual[field] = _to_int(request.form.get(field))
    db = get_db()
    db.execute("UPDATE matches SET manual_stats_json = %s WHERE id = %s", (json.dumps(manual), match_id))
    db.commit()
    flash("Score du match enregistré.", "success")
    next_url = _destination_sure(request.form.get("next"), url_for("match_detail", match_id=match_id))
    return redirect(next_url)


@app.route("/admin/export")
@admin_required
def export_data():
    """Télécharge une sauvegarde complète (JSON) de tous les matchs enregistrés.
    À utiliser avant toute mise à jour du site pour ne jamais perdre de données."""
    db = get_db()
    rows = db.execute("SELECT * FROM matches ORDER BY id").fetchall()
    data = [dict(r) for r in rows]
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    _kv_set(db, "last_download", datetime.utcnow().isoformat(timespec="seconds"))
    db.commit()
    return Response(
        payload,
        mimetype="application/json",
        headers={"Content-Disposition": f"attachment; filename=rugby_analytics_sauvegarde_{ts}.json"},
    )


@app.route("/admin/sauvegardes")
@admin_required
def admin_backups():
    db = get_db()
    rows = db.execute("SELECT id, created_at, kind, n_matches, OCTET_LENGTH(data) AS size FROM app_backups ORDER BY id DESC").fetchall()
    return render_template("admin_backups.html", backups=rows, status=backup_status())


@app.route("/admin/sauvegardes/maintenant", methods=["POST"])
@admin_required
def admin_backup_now():
    flash("Instantané créé." if make_snapshot("manuel") else "Aucun match à sauvegarder.", "success")
    return redirect(url_for("admin_backups"))


@app.route("/admin/sauvegardes/<int:backup_id>")
@admin_required
def admin_backup_download(backup_id):
    r = get_db().execute("SELECT created_at, data FROM app_backups WHERE id = %s", (backup_id,)).fetchone()
    if not r:
        abort(404)
    ts = r["created_at"].replace(":", "").replace("-", "").replace("T", "_")
    return Response(gzip.decompress(bytes(r["data"])), mimetype="application/json",
                    headers={"Content-Disposition": f"attachment; filename=rugby_analytics_instantane_{ts}.json"})


@app.route("/admin/export-ppid")
@admin_required
def export_ppid():
    """Sauvegarde JSON du cahier d'entraînement (PPID) : joueurs, points d'étape rugby et
    physique, entretiens et tâches. Sert à reprendre ces données dans la mini-application
    du staff hébergée sur Claude. Volontairement SANS e-mails ni mots de passe des joueurs
    (seuls les noms, postes et groupes sortent du site), et sans les documents déposés
    (fichiers trop lourds, ils restent sur le site)."""
    db = get_db()
    players = db.execute(
        """SELECT p.id, p.first_name, p.last_name, p.ppid_position, g.name AS group_name
           FROM players p LEFT JOIN player_groups g ON g.id = p.group_id
           ORDER BY p.last_name, p.first_name"""
    ).fetchall()

    def _rows(sql):
        return [dict(r) for r in db.execute(sql).fetchall()]

    payload = {
        "format": "ppid-export-v1",
        "exported_at": datetime.utcnow().isoformat(),
        "players": [dict(p) for p in players],
        "rugby_evals": _rows("""SELECT id, player_id, period_label, eval_date, ratings, objectifs,
                                       entrainements, couleurs, created_at, updated_at
                                FROM ppid_rugby_evals ORDER BY id"""),
        "physical_evals": _rows("""SELECT id, player_id, period_label, eval_date, ratings, commentaires,
                                          axe_musculation, axe_terrain, couleurs, created_at, updated_at
                                   FROM ppid_physical_evals ORDER BY id"""),
        "entretiens": _rows("""SELECT id, player_id, entretien_date, entretien_type, notes, couleurs, created_at
                               FROM ppid_entretiens ORDER BY id"""),
        "taches": _rows("""SELECT id, player_id, title, description, status, couleurs, created_at, updated_at
                           FROM charges_items ORDER BY id"""),
    }
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    return Response(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        mimetype="application/json",
        headers={"Content-Disposition": f"attachment; filename=cahier_entrainement_{ts}.json"},
    )


@app.route("/admin/export-stats-joueurs")
@admin_required
def export_stats_joueurs():
    """Fichier JSON des stats individuelles de chaque joueur (cumul sur les matchs
    sélectionnés, par défaut toute la saison), à importer dans la mini-application du staff
    hébergée sur Claude, qui n'a pas accès aux matchs. Mêmes tableaux et mêmes chiffres que
    la fiche « Mes stats » / cahier d'entraînement du site ; un joueur dont le nom de famille
    n'est codé dans aucun match sort avec matched=false et sans chiffres."""
    db = get_db()
    players = db.execute(
        """SELECT p.id, p.first_name, p.last_name FROM players p ORDER BY p.last_name, p.first_name"""
    ).fetchall()
    matches_with_instances, selected, _ids, _qs = _season_context()
    instances = _season_instances(selected)
    out = []
    if instances:
        attack = compute_player_attack_table(instances)
        defense = compute_player_defense_table(instances)
        ruck = compute_player_ruck_table(instances)
        bilan = compute_player_bilan_table(instances, attack_table=attack, defense_table=defense, ruck_table=ruck)
        by = {k: {r["name"]: r for r in t["rows"]} for k, t in
              (("attack", attack), ("defense", defense), ("ruck", ruck), ("bilan", bilan))}
        coded = {n: _normalize_name(n) for n in set(by["attack"]) | set(by["defense"]) | set(by["ruck"])}
    for p in players:
        entry = {"site_id": p["id"], "first_name": p["first_name"], "last_name": p["last_name"], "matched": False}
        if instances:
            target = _normalize_name(p["last_name"])
            name = next((n for n, norm in coded.items() if norm == target), None)
            if name:
                entry.update({
                    "matched": True, "coded_name": name,
                    "matches_played": sum(1 for m in selected
                                          if any(i["kind"] == "player" and i["code_raw"] == name for i in m["instances"])),
                    "attack": by["attack"].get(name), "defense": by["defense"].get(name),
                    "ruck": by["ruck"].get(name), "bilan": by["bilan"].get(name),
                })
        out.append(entry)
    payload = {
        "format": "player-stats-v1", "exported_at": datetime.utcnow().isoformat(),
        "total_matches": len(matches_with_instances), "selected_matches": len(selected),
        "players": out,
    }
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    return Response(
        json.dumps(payload, ensure_ascii=False, indent=1, default=str),
        mimetype="application/json",
        headers={"Content-Disposition": f"attachment; filename=stats_joueurs_{ts}.json"},
    )


def _ppid_norm_name(first, last):
    """Prénom + nom comparables (casse, accents, espaces) pour retrouver un joueur du site
    à partir d'une fiche créée dans la mini-application, qui n'a pas d'identifiant du site."""
    txt = unicodedata.normalize("NFKD", f"{first or ''} {last or ''}")
    txt = "".join(c for c in txt if not unicodedata.combining(c))
    return " ".join(txt.lower().split())


@app.route("/admin/import-ppid", methods=["GET", "POST"])
@admin_required
def import_ppid():
    """Reprend dans le site le cahier d'entraînement exporté depuis la mini-application du
    staff (bouton « Exporter vers le site ») — ou un export du site lui-même. Ajoute ce qui
    est nouveau et met à jour ce qui existe déjà (repéré par l'id du site ou par ext_id),
    sans jamais rien supprimer : une fiche supprimée dans la mini-app reste sur le site.
    Les joueurs sont retrouvés par leur id du site, sinon par prénom + nom ; un joueur
    inconnu du site n'est pas créé (il faut un e-mail) et ses fiches sont signalées."""
    if request.method == "GET":
        return render_template("admin_import_ppid.html", summary=None)
    file = request.files.get("ppid_file")
    if not file or file.filename == "":
        flash("Merci de sélectionner le fichier exporté (.json).", "error")
        return redirect(url_for("import_ppid"))
    try:
        data = json.loads(file.read().decode("utf-8"))
    except Exception as exc:
        flash(f"Fichier illisible : {exc}", "error")
        return redirect(url_for("import_ppid"))
    if not isinstance(data, dict) or data.get("format") != "ppid-export-v1":
        flash("Ce fichier n'est pas un export du cahier d'entraînement.", "error")
        return redirect(url_for("import_ppid"))

    db = get_db()
    now = datetime.utcnow().isoformat()
    by = "mini-app"
    summary = {"players_updated": 0, "players_unknown": [], "skipped_items": 0}
    for kind in ("rugby", "physique", "entretiens", "taches", "liens"):
        summary[kind] = {"added": 0, "updated": 0}

    site_players = db.execute("SELECT id, first_name, last_name, ppid_position, group_id FROM players").fetchall()
    by_id = {p["id"]: p for p in site_players}
    by_name = {_ppid_norm_name(p["first_name"], p["last_name"]): p for p in site_players}
    groups = {g["name"]: g["id"] for g in db.execute("SELECT id, name FROM player_groups").fetchall()}

    player_map = {}  # clé du fichier (ext_id ou id) -> id du joueur sur le site
    for p in data.get("players") or []:
        site = by_id.get(p.get("id")) if p.get("id") is not None else None
        if not site:
            site = by_name.get(_ppid_norm_name(p.get("first_name"), p.get("last_name")))
        if not site:
            summary["players_unknown"].append(f"{p.get('first_name', '')} {p.get('last_name', '')}".strip())
            continue
        for key in (p.get("ext_id"), p.get("id")):
            if key is not None:
                player_map[str(key)] = site["id"]
        new_pos = p.get("ppid_position") if p.get("ppid_position") in PPID_POSITIONS else site["ppid_position"]
        new_group = groups.get(p.get("group_name"), site["group_id"])
        if new_pos != site["ppid_position"] or new_group != site["group_id"]:
            db.execute("UPDATE players SET ppid_position = %s, group_id = %s WHERE id = %s", (new_pos, new_group, site["id"]))
            summary["players_updated"] += 1

    def _player_for(item, allow_general=False):
        for key in (item.get("player_ext"), item.get("player_id")):
            if key is not None and str(key) in player_map:
                return player_map[str(key)]
        if allow_general and item.get("player_ext") is None and item.get("player_id") is None:
            return None
        return False  # joueur introuvable : on saute la ligne

    def _existing(table, item, pid):
        # L'id du site n'est retenu que s'il désigne bien une fiche du MÊME joueur : garde-fou
        # contre un fichier venu d'une autre base, où les numéros ne correspondraient pas.
        if item.get("id") is not None:
            row = db.execute(f"SELECT id FROM {table} WHERE id = %s AND player_id IS NOT DISTINCT FROM %s",
                             (item["id"], pid)).fetchone()
            if row:
                return row["id"]
        if item.get("ext_id"):
            row = db.execute(f"SELECT id FROM {table} WHERE ext_id = %s", (item["ext_id"],)).fetchone()
            if row:
                return row["id"]
        return None

    def _ratings(raw):
        if isinstance(raw, str):
            return raw or "{}"
        return json.dumps(raw or {}, ensure_ascii=False)

    def _couleurs(item):
        # Clé absente (ancien export) -> None : la mise à jour garde les couleurs déjà en base
        # (COALESCE) ; clé présente, même vide -> on applique ce que dit le fichier.
        if "couleurs" not in item:
            return None
        return json.dumps(_text_colors_view(item.get("couleurs")), ensure_ascii=False)

    for ev in data.get("rugby_evals") or []:
        pid = _player_for(ev)
        if pid is False:
            summary["skipped_items"] += 1
            continue
        values = (ev.get("period_label") or "Point d'étape", ev.get("eval_date"), _ratings(ev.get("ratings")),
                  ev.get("objectifs"), ev.get("entrainements"), _couleurs(ev))
        row_id = _existing("ppid_rugby_evals", ev, pid)
        if row_id:
            db.execute("""UPDATE ppid_rugby_evals SET period_label = %s, eval_date = %s, ratings = %s,
                          objectifs = %s, entrainements = %s, couleurs = COALESCE(%s, couleurs), updated_at = %s WHERE id = %s""", values + (now, row_id))
            summary["rugby"]["updated"] += 1
        else:
            db.execute("""INSERT INTO ppid_rugby_evals (player_id, period_label, eval_date, ratings, objectifs,
                          entrainements, couleurs, created_by, created_at, ext_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                       (pid,) + values + (by, ev.get("created_at") or now, ev.get("ext_id")))
            summary["rugby"]["added"] += 1

    for ev in data.get("physical_evals") or []:
        pid = _player_for(ev)
        if pid is False:
            summary["skipped_items"] += 1
            continue
        values = (ev.get("period_label") or "Point d'étape", ev.get("eval_date"), _ratings(ev.get("ratings")),
                  ev.get("commentaires"), ev.get("axe_musculation"), ev.get("axe_terrain"), _couleurs(ev))
        row_id = _existing("ppid_physical_evals", ev, pid)
        if row_id:
            db.execute("""UPDATE ppid_physical_evals SET period_label = %s, eval_date = %s, ratings = %s, commentaires = %s,
                          axe_musculation = %s, axe_terrain = %s, couleurs = COALESCE(%s, couleurs), updated_at = %s WHERE id = %s""", values + (now, row_id))
            summary["physique"]["updated"] += 1
        else:
            db.execute("""INSERT INTO ppid_physical_evals (player_id, period_label, eval_date, ratings, commentaires,
                          axe_musculation, axe_terrain, couleurs, created_by, created_at, ext_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                       (pid,) + values + (by, ev.get("created_at") or now, ev.get("ext_id")))
            summary["physique"]["added"] += 1

    for e in data.get("entretiens") or []:
        pid = _player_for(e)
        if pid is False:
            summary["skipped_items"] += 1
            continue
        etype = e.get("entretien_type") if e.get("entretien_type") in PPID_ENTRETIEN_TYPES else "Autre"
        values = (e.get("entretien_date") or now[:10], etype, e.get("notes"), _couleurs(e))
        row_id = _existing("ppid_entretiens", e, pid)
        if row_id:
            db.execute("""UPDATE ppid_entretiens SET entretien_date = %s, entretien_type = %s, notes = %s,
                          couleurs = COALESCE(%s, couleurs), updated_at = %s WHERE id = %s""", values + (now, row_id))
            summary["entretiens"]["updated"] += 1
        else:
            db.execute("""INSERT INTO ppid_entretiens (player_id, entretien_date, entretien_type, notes, couleurs, created_by,
                          created_at, ext_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                       (pid,) + values + (by, e.get("created_at") or now, e.get("ext_id")))
            summary["entretiens"]["added"] += 1

    for t in data.get("taches") or []:
        pid = _player_for(t, allow_general=True)
        if pid is False:
            summary["skipped_items"] += 1
            continue
        status = t.get("status") if t.get("status") in CHARGES_STATUSES else "a_faire"
        values = (t.get("title") or "Tâche", t.get("description"), status, _couleurs(t))
        row_id = _existing("charges_items", t, pid)
        if row_id:
            db.execute("UPDATE charges_items SET title = %s, description = %s, status = %s, couleurs = COALESCE(%s, couleurs), updated_at = %s WHERE id = %s",
                       values + (now, row_id))
            summary["taches"]["updated"] += 1
        else:
            db.execute("""INSERT INTO charges_items (title, description, status, couleurs, created_by, created_at, player_id, ext_id)
                          VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", values + (by, t.get("created_at") or now, pid, t.get("ext_id")))
            summary["taches"]["added"] += 1

    for d in data.get("links") or []:
        pid = _player_for(d)
        url = (d.get("url") or "").strip()
        if pid is False or not url.startswith(("http://", "https://")):
            summary["skipped_items"] += 1
            continue
        row = db.execute("SELECT id FROM documents WHERE ext_id = %s", (d.get("ext_id"),)).fetchone() if d.get("ext_id") else None
        if row:
            db.execute("UPDATE documents SET url = %s, title = %s WHERE id = %s", (url, d.get("title") or url, row["id"]))
            summary["liens"]["updated"] += 1
        else:
            db.execute("""INSERT INTO documents (kind, url, title, uploaded_by, uploaded_at, visibility, shared_player_id, ext_id)
                          VALUES ('link', %s, %s, %s, %s, 'player', %s, %s)""",
                       (url, d.get("title") or url, by, d.get("created_at") or now, pid, d.get("ext_id")))
            summary["liens"]["added"] += 1

    db.commit()
    summary["files_not_included"] = data.get("files_not_included") or 0
    return render_template("admin_import_ppid.html", summary=summary)


@app.route("/admin/import", methods=["GET", "POST"])
@admin_required
def import_data():
    """Recharge des matchs depuis un fichier de sauvegarde JSON (généré par 'Sauvegarder
    les données'). Sert à restaurer les données juste après un changement de base de
    données, ou si besoin de récupérer une ancienne sauvegarde."""
    if request.method == "GET":
        return render_template("admin_import.html")
    file = request.files.get("backup_file")
    if not file or file.filename == "":
        flash("Merci de sélectionner un fichier de sauvegarde JSON.", "error")
        return redirect(url_for("import_data"))
    try:
        data = json.loads(file.read().decode("utf-8"))
    except Exception as exc:
        flash(f"Fichier de sauvegarde invalide : {exc}", "error")
        return redirect(url_for("import_data"))
    make_snapshot("avant restauration")
    db = get_db()
    imported = 0
    # Toutes les colonnes de la sauvegarde que la table connaît : minutes et cartons
    # (player_match_stats_json), score, plan de ligne, vue d'ensemble… pas seulement les 15
    # premières — sinon la restauration perdait les minutes et donc les notes.
    table_cols = {r["column_name"] for r in db.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'matches'").fetchall()}
    for m in data:
        cols = [c for c in m if c in table_cols and c != "id"]
        if not cols:
            continue
        db.execute(
            f"INSERT INTO matches ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
            tuple(m[c] for c in cols),
        )
        imported += 1
    db.commit()
    flash(f"{imported} match(s) importé(s) depuis la sauvegarde.", "success")
    return redirect(url_for("index"))


def _replace_xml_diff(match, parsed):
    """Aperçu d'un remplacement de XML : ce qui change dans les stats et ce que le nouveau
    fichier ne permet plus de retrouver (saisies rattachées à une action, joueurs de la compo)."""
    new_stats, _players = aggregate_match_stats(parsed["instances"])
    old_stats = match.get("stats") or {}
    changes = []
    for cat in sorted(set(old_stats) | set(new_stats)):
        o, n = old_stats.get(cat) or {}, new_stats.get(cat) or {}
        for side, lab in (("own", "nous"), ("adverse", "adverse")):
            a, b = (o.get(side) or {}).get("count", 0), (n.get(side) or {}).get("count", 0)
            if a != b:
                changes.append({"cat": cat, "side": lab, "avant": a, "apres": b, "delta": b - a})
    changes.sort(key=lambda c: -abs(c["delta"]))
    manual = match.get("manual_stats") or {}
    lost = []
    try:
        z = compute_zone_gold_log(parsed["instances"], overrides=None)
        keys = {r["key"] for side in ("own", "adverse") for r in (z.get(side) or {}).get("rows", [])}
        n = sum(1 for side in ("own", "adverse") for k, e in ((manual.get("zone_gold") or {}).get(side) or {}).items()
                if (e or {}).get("origine") and k not in keys)
        if n:
            lost.append(f"{n} origine(s) Zone Gold rattachée(s) à une action qui n'existe plus")
    except Exception:
        pass
    try:
        t = compute_touches_page(parsed["instances"], {})
        keys = {r["key"] for r in t["rows"]}
        n = sum(1 for k, e in (manual.get("touches") or {}).items() if any((e or {}).values()) and k not in keys)
        if n:
            lost.append(f"{n} saisie(s) de Touches (lancement, lancer, annonce) rattachée(s) à une action qui n'existe plus")
    except Exception:
        pass
    xml_players = set(_new_convention_player_names(parsed["instances"]))
    old_players = set(_new_convention_player_names(match.get("instances") or []))
    xml_keys = {_name_key(n.split(".")[-1]) for n in xml_players}
    comp_absents = [c for c in (match.get("composition") or []) if c and xml_keys and _name_key(c) not in xml_keys]
    return {"avant": match.get("total_instances") or 0, "apres": len(parsed["instances"]),
            "changes": changes[:20], "n_changes": len(changes), "lost": lost,
            "nouveaux": sorted(xml_players - old_players), "disparus": sorted(old_players - xml_players),
            "comp_absents": comp_absents}


def _apply_replace_xml(match_id, match, parsed, filename):
    stats, players = aggregate_match_stats(parsed["instances"])
    zones = aggregate_zones(parsed["instances"])
    row_order = player_row_order(parsed["instances"], parsed.get("row_order"))
    db = get_db()
    make_snapshot("avant remplacement XML")
    db.execute(
        """UPDATE matches SET filename = %s, own_team_tag = %s, total_instances = %s,
           stats_json = %s, players_json = %s, zones_json = %s, instances_json = %s,
           row_order_json = %s WHERE id = %s""",
        (filename, parsed["own_team_tag"] or match.get("own_team_tag"), len(parsed["instances"]),
         json.dumps(stats), json.dumps(players), json.dumps(zones),
         json.dumps(parsed["instances"]), json.dumps(row_order), match_id),
    )
    db.commit()


@app.route("/match/<int:match_id>/remplacer-xml", methods=["POST"])
@admin_required
def match_replace_xml(match_id):
    """Remplace le fichier XML d'un match déjà importé (version recodée ou complétée dans
    Sportscode) SANS créer de nouveau match. En deux temps : le fichier est d'abord analysé et
    un résumé s'affiche (ce qui change, ce qui ne sera plus retrouvé) ; le remplacement n'a lieu
    qu'après confirmation. Composition, minutes, score, Discipline, Zone Gold et Touches saisis
    sur le site sont conservés (une saisie rattachée à une action se retrouve tant que l'action
    garde le même début dans le nouveau fichier). Un instantané est pris juste avant."""
    match = _get_match_or_404(match_id)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    token = (request.form.get("token") or "").strip()
    if token:
        if not re.fullmatch(r"[0-9a-f]{32}", token):
            abort(400)
        save_path = os.path.join(UPLOAD_DIR, f"pending_{match_id}_{token}.xml")
        if not os.path.exists(save_path):
            flash("L'aperçu a expiré : recharge le fichier.", "error")
            return redirect(url_for("match_detail", match_id=match_id))
        filename = (request.form.get("filename") or "match.xml")[:200]
    else:
        file = request.files.get("xml_file")
        if not file or file.filename == "":
            flash("Merci de sélectionner le nouveau fichier XML Sportscode.", "error")
            return redirect(url_for("match_detail", match_id=match_id))
        token = uuid.uuid4().hex
        save_path = os.path.join(UPLOAD_DIR, f"pending_{match_id}_{token}.xml")
        file.save(save_path)
        filename = file.filename
    try:
        parsed = parse_sportscode_xml(save_path)
    except Exception as exc:
        flash(f"Erreur lors de la lecture du fichier XML : {exc}", "error")
        return redirect(url_for("match_detail", match_id=match_id))
    if not parsed.get("instances"):
        flash("Ce fichier ne contient aucune action codée : l'ancien XML est conservé.", "error")
        return redirect(url_for("match_detail", match_id=match_id))
    if not request.form.get("confirmer"):
        return render_template("match_replace_preview.html", match=match, diff=_replace_xml_diff(match, parsed),
                               token=token, filename=filename)
    avant = match.get("total_instances") or 0
    _apply_replace_xml(match_id, match, parsed, filename)
    try:
        os.replace(save_path, os.path.join(UPLOAD_DIR, f"{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{secure_filename(filename) or 'match.xml'}"))
    except OSError:
        pass
    flash(f"XML remplacé : {len(parsed['instances'])} actions codées (avant : {avant}). "
          "Composition et saisies manuelles conservées.", "success")
    return redirect(url_for("match_detail", match_id=match_id))


@app.route("/match/<int:match_id>/modifier", methods=["POST"])
@admin_required
def match_edit_info(match_id):
    db = get_db()
    own = (request.form.get("own_team") or "").strip()
    opp = (request.form.get("opponent") or "").strip()
    if not own or not opp:
        flash("Les deux équipes sont obligatoires.", "error")
        return redirect(request.referrer or url_for("index"))
    db.execute(
        "UPDATE matches SET own_team = %s, opponent = %s, match_date = %s, competition = %s, venue = %s, journee = %s, match_type = %s, hudl_url = %s, hudl_offset = %s WHERE id = %s",
        (own, opp, (request.form.get("match_date") or "").strip() or None,
         (request.form.get("competition") or "").strip() or None,
         (request.form.get("venue") or "").strip() or None,
         (request.form.get("journee") or "").strip() or None,
         _type_match(request.form.get("match_type")), _hudl_url(request.form.get("hudl_url")),
         _hudl_offset(request.form.get("hudl_offset")), match_id),
    )
    db.commit()
    flash("Match modifié.", "success")
    return redirect(request.referrer or url_for("match_detail", match_id=match_id))


@app.route("/match/<int:match_id>/delete", methods=["POST"])
@admin_required
def delete_match(match_id):
    db = get_db()
    make_snapshot("avant suppression")
    db.execute("DELETE FROM matches WHERE id = %s", (match_id,))
    db.commit()
    flash("Match supprimé.", "success")
    return redirect(url_for("index"))












# Comparaison "Nissa vs adversaire" sur la fiche Vue d'ensemble : uniquement des pourcentages
# (jamais des totaux bruts), pour ne jamais mélanger un cumul sur nos matchs codés avec un
# cumul sur toute la saison Pro D2 de l'adversaire — deux échelles différentes qui rendraient
# une comparaison de totaux absurde. Même en pourcentage, nos stats viennent de notre propre
# codage vidéo (Sportscode) et celles de l'adversaire du prestataire officiel Pro D2 : les
# méthodologies de calcul peuvent différer légèrement, d'où l'avertissement affiché avec.












# ---- Cache des calculs de saison ------------------------------------------------------------
# Avant : chaque page de saison relisait tous les matchs (des Mo de JSON) depuis la base puis
# refaisait tous les calculs. Maintenant : chaque match n'est relu que s'il a changé (empreinte
# md5 de sa ligne, calculée côté base), et les résultats des gros calculs sont gardés tant que
# les matchs et les petites tables de réglages n'ont pas changé. Aucun risque de chiffres périmés :
# la moindre modification change l'empreinte.
_MATCH_CACHE = {}        # id -> (empreinte, match)
_RESULT_CACHE = {}       # clé -> résultat
_CACHE_LOCK = threading.Lock()
_MATCH_CACHE_MAX = 40
_RESULT_CACHE_MAX = 40
_DEPS_TABLES = ("players", "stats_player_postes", "bareme_reglages", "gp_cibles")


def _deps_signature():
    """Empreinte des petites tables qui influencent les calculs (postes, barème, objectifs)."""
    if not hasattr(g, "_deps_sig"):
        db = get_db()
        parts = []
        for t in _DEPS_TABLES:
            try:
                r = db.execute(f"SELECT md5(coalesce(string_agg(x::text, ',' ORDER BY x::text), '')) AS s FROM {t} x").fetchone()
                parts.append(r["s"])
            except Exception:
                db._conn.rollback()
                parts.append("?")
        g._deps_sig = "|".join(parts)
    return g._deps_sig


def _cached_result(name, selected, compute, extra="", copy_result=True):
    """Résultat gardé en mémoire (et en base, voir « Cache persistant ») tant que les matchs
    sélectionnés et les réglages sont inchangés."""
    key = (name, tuple((m["id"], m.get("_cle_row") or m.get("_sig")) for m in selected), _deps_signature(), extra)
    with _CACHE_LOCK:
        hit = _RESULT_CACHE.get(key)
    if hit is not None:
        return copy.deepcopy(hit) if copy_result else hit
    persistable = bool(selected) and all(m.get("_cle_row") for m in selected)
    cle_base = "page|" + hashlib.md5(repr(key).encode("utf-8", "replace")).hexdigest()
    if persistable:
        trouve = _parser.store_get(cle_base)
        if trouve is not None:
            value = trouve[0]
            with _CACHE_LOCK:
                _RESULT_CACHE[key] = copy.deepcopy(value) if copy_result else value
                while len(_RESULT_CACHE) > _RESULT_CACHE_MAX:
                    _RESULT_CACHE.pop(next(iter(_RESULT_CACHE)))
            return value
    value = compute()
    with _CACHE_LOCK:
        _RESULT_CACHE[key] = copy.deepcopy(value) if copy_result else value
        while len(_RESULT_CACHE) > _RESULT_CACHE_MAX:
            _RESULT_CACHE.pop(next(iter(_RESULT_CACHE)))
    if persistable:
        _parser.store_set(cle_base, value)
    return value


# ---- Cache persistant ------------------------------------------------------------------------
# Les gros calculs (par match, et les pages de saison) sont gardés en base : après une mise en
# veille de Render ou un redémarrage, ils sont relus au lieu d'être recalculés (3 s à 13 s selon la
# page avec 20 matchs). Sûretés :
#  - la clé contient l'empreinte COMPLÈTE du contenu des matchs concernés : une modification change
#    la clé, rien de périmé n'est servi ;
#  - elle contient aussi la version du code (empreinte des fichiers .py) : chaque déploiement repart
#    d'un cache vide, aucune ancienne formule ne survit ;
#  - chaque entrée est signée (HMAC avec la clé secrète) et n'est relue qu'après vérification.
_PERSIST_FICHIERS = ("app.py", "parser.py", "parser_ubb.py", "bareme.py", "compte_rendu.py")
_PERSIST_ACTIF = os.environ.get("CALC_CACHE", "1") != "0"


def _version_code():
    h = hashlib.md5()
    base = os.path.dirname(os.path.abspath(__file__))
    for f in _PERSIST_FICHIERS:
        try:
            with open(os.path.join(base, f), "rb") as fh:
                h.update(fh.read())
        except OSError:
            pass
    return h.hexdigest()[:16]


_PERSIST_VER = _version_code()
_PERSIST_MEM = {}
_PERSIST_OCTETS = 0
_PERSIST_MAX_OCTETS = 40 * 1024 * 1024   # plafond de mémoire : au-delà, on ne garde plus de nouveaux résultats
_PERSIST_LOCK = threading.Lock()
_PERSIST_PRET = False
_PERSIST_Q = queue.Queue(maxsize=3000)
_PERSIST_ECRIVAIN = None


def _persist_sha(k):
    return hashlib.sha256((_PERSIST_VER + "|" + k).encode("utf-8", "replace")).hexdigest()


# Clé de signature : SECRET_KEY si elle est définie (cas normal), sinon l'adresse de la base (secrète
# et stable d'un redémarrage à l'autre, contrairement à la clé aléatoire de secours de la session).
_PERSIST_CLE = (os.environ.get("SECRET_KEY") or DATABASE_URL or "").encode("utf-8")


def _persist_hmac(sha, b):
    return hmac.new(_PERSIST_CLE, sha.encode("ascii") + b, "sha256").hexdigest()


def _persist_charger():
    """Charge une fois (au démarrage ou à la première demande) les entrées de la version courante."""
    global _PERSIST_PRET
    with _PERSIST_LOCK:
        if _PERSIST_PRET:
            return
        _PERSIST_PRET = True
        try:
            conn = _connect()
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute("""CREATE TABLE IF NOT EXISTS calc_cache (
                k TEXT PRIMARY KEY, ver TEXT NOT NULL, h TEXT NOT NULL, v BYTEA NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
            cur.execute("DELETE FROM calc_cache WHERE ver <> %s", (_PERSIST_VER,))
            cur.execute("SELECT count(*) FROM calc_cache")
            if cur.fetchone()[0] > 4000:     # la table ne doit pas grossir sans limite
                cur.execute("DELETE FROM calc_cache WHERE k IN (SELECT k FROM calc_cache ORDER BY created_at LIMIT 2000)")
            cur.execute("SELECT k, h, v FROM calc_cache ORDER BY created_at DESC")
            global _PERSIST_OCTETS
            for k, h, v in cur.fetchall():
                b = bytes(v)
                if _PERSIST_OCTETS + len(b) > _PERSIST_MAX_OCTETS:
                    continue
                if hmac.compare_digest(h, _persist_hmac(k, b)):
                    _PERSIST_MEM[k] = b
                    _PERSIST_OCTETS += len(b)
            conn.close()
        except Exception as e:
            print("Cache persistant indisponible :", e, flush=True)


def _persist_get(k):
    _persist_charger()
    return _PERSIST_MEM.get(_persist_sha(k))


def _persist_ecrire_boucle():
    conn = None
    while True:
        sha, b = _PERSIST_Q.get()
        try:
            if conn is None or conn.closed:
                conn = _connect()
                conn.autocommit = True
            cur = conn.cursor()
            cur.execute("INSERT INTO calc_cache (k, ver, h, v) VALUES (%s, %s, %s, %s) ON CONFLICT (k) DO NOTHING",
                        (sha, _PERSIST_VER, _persist_hmac(sha, b), psycopg2.Binary(b)))
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            conn = None


def _persist_set(k, b):
    global _PERSIST_ECRIVAIN, _PERSIST_OCTETS
    sha = _persist_sha(k)
    if sha not in _PERSIST_MEM:
        if _PERSIST_OCTETS + len(b) > _PERSIST_MAX_OCTETS:
            return
        _PERSIST_OCTETS += len(b)
    _PERSIST_MEM[sha] = b
    if _PERSIST_ECRIVAIN is None:
        with _PERSIST_LOCK:
            if _PERSIST_ECRIVAIN is None:
                _PERSIST_ECRIVAIN = threading.Thread(target=_persist_ecrire_boucle, daemon=True, name="calc-cache-ecrivain")
                _PERSIST_ECRIVAIN.start()
    try:
        _PERSIST_Q.put_nowait((sha, b))
    except queue.Full:
        pass


if _PERSIST_ACTIF:
    _parser.STORE_BRANCHEMENT["get"] = _persist_get
    _parser.STORE_BRANCHEMENT["set"] = _persist_set


# ---- Préchauffage ----------------------------------------------------------------------------
PRECHAUFFAGE_PAGES = [
    "/season/bilan", "/season/bilan-attaque", "/season/bilan-defense", "/season/csc", "/season/discipline",
    "/season/jeu-au-pied", "/season/joueurs", "/season/melees", "/season/possessions", "/season/review",
    "/season/surfeurs", "/season/tirs", "/season/touches", "/season/zone-gold", "/season/gagner-perdre",
    "/season/comparer", "/season/fiche", "/season/notes", "/season/style-de-jeu",
]
_prechauffage_lock = threading.Lock()
_prechauffage_timer = None


def _prechauffer():
    """Visite en arrière-plan les pages de saison avec un compte admin interne : leurs calculs
    sont alors prêts (en mémoire et en base) avant que quelqu'un les ouvre."""
    t0 = time.time()
    try:
        _persist_charger()
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["logged_in"] = True
            sess["is_admin"] = True
        for url in PRECHAUFFAGE_PAGES:
            try:
                client.get(url)
            except Exception:
                pass
            time.sleep(0.05)
        print("Préchauffage terminé en %.1f s" % (time.time() - t0), flush=True)
    except Exception as e:
        print("Préchauffage interrompu :", e, flush=True)
    finally:
        # rend au système la mémoire des calculs intermédiaires (le serveur est limité à 512 Mo)
        try:
            import gc
            gc.collect()
        except Exception:
            pass


def demarrer_prechauffage(delai=1.0):
    """Lance le préchauffage en arrière-plan (appelé au démarrage du serveur, voir gunicorn.conf.py,
    et après chaque modification de données)."""
    global _prechauffage_timer
    with _prechauffage_lock:
        if _prechauffage_timer is not None:
            _prechauffage_timer.cancel()
        _prechauffage_timer = threading.Timer(delai, _prechauffer)
        _prechauffage_timer.daemon = True
        _prechauffage_timer.start()


@app.after_request
def _prechauffer_apres_modification(response):
    """Après un envoi de données réussi (import, remplacement de XML, saisie), on réchauffe les
    pages une fois les choses calmes (5 s), au lieu de laisser le prochain visiteur payer le calcul."""
    if request.method == "POST" and response.status_code < 400 and not app.testing and not LOCAL_DEV:
        demarrer_prechauffage(delai=5.0)
    return response


def _calcul_autres_matchs(nom, fonction, matches_with_instances, match_id):
    """Moyennes « du reste de la saison » d'un match (tous les autres matchs) : gardées tant qu'aucun
    de ces autres matchs ne change, au lieu d'être recalculées à chaque ouverture d'une page de match."""
    autres = [m for m in matches_with_instances if m["id"] != match_id and m["instances"]]
    if not autres:
        return fonction(matches_with_instances, exclude_id=match_id)
    return _cached_result(nom, autres, lambda: fonction(matches_with_instances, exclude_id=match_id))


def _season_context():
    """Matchs sélectionnés pour le cumul saison (case à cocher sur /season, conservée via
    ?m=id&m=id... sur toutes les pages secteur saison) + la query string à réutiliser dans
    les liens du sous-menu pour ne pas perdre la sélection en changeant d'onglet."""
    db = get_db()
    sigs = db.execute(
        # Signature = numéro de la dernière transaction qui a modifié la ligne (xmin) : change à
        # chaque modification du match, sans relire ni décompresser les centaines de Ko de JSON de
        # chaque match (l'ancienne empreinte md5 de toute la ligne les relisait à CHAQUE page).
        "SELECT id, m.xmin::text AS sig FROM matches m ORDER BY COALESCE(m.match_date, m.created_at), m.id"
    ).fetchall()
    ids = [r["id"] for r in sigs]
    sigmap = {r["id"]: r["sig"] for r in sigs}
    with _CACHE_LOCK:
        need = [i for i in ids if _MATCH_CACHE.get(i, (None, None))[0] != sigmap[i]]
    if need:
        fresh = {}
        for r in db.execute("SELECT * FROM matches WHERE id = ANY(%s)", (need,)).fetchall():
            m = _row_to_match(r)
            m["_sig"] = sigmap.get(m["id"])
            fresh[m["id"]] = (m["_sig"], m)
        with _CACHE_LOCK:
            _MATCH_CACHE.update(fresh)
    with _CACHE_LOCK:
        for k in [k for k in _MATCH_CACHE if k not in sigmap]:
            del _MATCH_CACHE[k]
        while len(_MATCH_CACHE) > _MATCH_CACHE_MAX:
            _MATCH_CACHE.pop(next(iter(_MATCH_CACHE)))
        all_matches = [_MATCH_CACHE[i][1] for i in ids if i in _MATCH_CACHE]
    matches_with_instances = [m for m in all_matches if m["instances"]]
    selected_ids_param = request.args.getlist("m")
    if selected_ids_param:
        selected_ids = {int(x) for x in selected_ids_param if x.isdigit()}
        selected = [m for m in matches_with_instances if m["id"] in selected_ids]
    else:
        # Par défaut : championnat uniquement. Un amical s'ajoute en le cochant (?m=id).
        selected = _hors_amicaux(matches_with_instances)
        selected_ids = {m["id"] for m in selected}
    qs = "&".join(f"m={i}" for i in sorted(selected_ids))
    return matches_with_instances, selected, selected_ids, qs


def _season_instances(selected):
    return _parser.combiner_instances(selected)






def _load_training_sessions():
    db = get_db()
    rows = db.execute(
        "SELECT * FROM training_sessions ORDER BY session_date DESC, id DESC"
    ).fetchall()
    sessions = []
    for r in rows:
        sessions.append({
            "id": r["id"],
            "session_date": r["session_date"],
            "items": json.loads(r["items_json"] or "[]"),
        })
    return sessions


def _season_player_tables(selected):
    return _cached_result("tables", selected, lambda: _season_player_tables_calc(selected))


def _season_player_tables_calc(selected):
    """Tableaux joueurs (bilan / attaque / défense / conquête) en TOTAL sur les matchs
    sélectionnés. Chaque match est calculé SEPAREMENT puis les compteurs sont additionnés
    (les pourcentages sont recalculés sur les totaux) : les calculs chronologiques (tirs au but
    rattachés au joueur, touches et mêlées gagnées, etc.) comparent des temps vidéo, qui ne
    doivent jamais se mélanger d'un match à l'autre."""
    noms = ("bilan", "attack", "defense", "ruck")
    par_match = []
    for m in selected:
        ins = m["instances"]
        attack = compute_player_attack_table(ins)
        defense = compute_player_defense_table(ins)
        ruck = compute_player_ruck_table(ins)
        bilan = compute_player_bilan_table(ins, attack_table=attack, defense_table=defense, ruck_table=ruck)
        par_match.append({"bilan": bilan, "attack": attack, "defense": defense, "ruck": ruck})
    out = {}
    for k in noms:
        lignes, totals = {}, {}
        for t in par_match:
            for r in t[k]["rows"]:
                lignes.setdefault(r["name"], []).append(r)
            for key, v in (t[k].get("totals") or {}).items():
                totals[key] = totals.get(key, 0) + v
        rows = []
        for name, ls in lignes.items():
            fused = _fusion_lignes(ls)
            fused["name"] = name
            rows.append(fused)
        if k == "bilan":
            rows.sort(key=lambda x: -x["bilan_net"])
        else:
            rows.sort(key=lambda x: x["name"].casefold())
        out[k] = {"rows": rows, "totals": totals}
    return out


def _facteur_80(minutes):
    """Facteur « par 80 min » d'un joueur : 80 / minutes cumulées, mais 1 (chiffres réels, jamais
    multipliés) tant qu'il n'a pas 80 minutes cumulées : extrapoler 10 minutes à 80 n'aurait pas de sens."""
    return 80.0 / minutes if minutes >= 80 else 1.0


def _tables_par_80(tabs, selected):
    """Tableaux joueurs de la saison ramenés à 80 minutes de jeu : chaque compteur d'un joueur est
    multiplié par 80 / (ses minutes cumulées, saisies sur la page Composition) ; les pourcentages ne
    changent pas. Un joueur sans minutes saisies ne peut pas être ramené à 80 min : il est écarté et
    renvoyé à part. La ligne « équipe » devient une moyenne par match (un match = 80 min).
    Sous 80 min cumulées, les chiffres restent réels (voir _facteur_80). Ne modifie pas `tabs` (résultat mis en cache)."""
    minutes = _season_minutes(selected)
    n = max(1, len(selected))
    est_compteur = lambda k, v: (isinstance(v, (int, float)) and not isinstance(v, bool) and not k.endswith("_pct"))
    sans, out = set(), {}
    for k, t in tabs.items():
        rows = []
        for r in t["rows"]:
            mn = minutes.get(r["name"])
            if not mn:
                sans.add(r["name"])
                continue
            f = _facteur_80(mn)
            rows.append({kk: (round(v * f, 2) if est_compteur(kk, v) else v) for kk, v in r.items()})
        tot = {kk: (round(v / n, 2) if est_compteur(kk, v) else v) for kk, v in (t.get("totals") or {}).items()}
        out[k] = {"rows": rows, "totals": tot}
    return out, sorted(sans), minutes


def _season_minutes(selected):
    """Minutes jouées en TOTAL sur les matchs sélectionnés, par code joueur du XML : les
    minutes saisies sur la page Composition de chaque match (nom du cahier) sont rattachées
    au code XML du même joueur (même rapprochement que la page d'un match), puis additionnées."""
    total = {}
    for m in selected:
        comp = m.get("composition") or []
        stats = m.get("player_match_stats") or {}
        if not any(comp) or not stats:
            continue
        xml_players = set(_new_convention_player_names(m["instances"]))
        slots = composition_ordered_names(comp, xml_players, m.get("row_order"))
        for cname, xname in zip(comp, slots):
            mn = (stats.get(cname) or {}).get("minutes") if cname else None
            if xname and mn:
                total[xname] = total.get(xname, 0) + int(mn)
    return total


def _match_infos_full(m):
    """{nom XML en minuscules: {"minutes", "poste" (principal saisi ou None), "yellow", "red"}} pour un
    match, d'après la page Composition (même rapprochement des noms que _season_minutes)."""
    comp = m.get("composition") or []
    stats = m.get("player_match_stats") or {}
    out = {}
    if not any(comp) or not stats:
        return out
    xml_players = set(_new_convention_player_names(m["instances"]))
    slots = composition_ordered_names(comp, xml_players, m.get("row_order"))
    for idx, (cname, xname) in enumerate(zip(comp, slots)):
        if not cname or not xname:
            continue
        st = stats.get(cname) or {}
        out[xname.strip().casefold()] = {"numero": idx + 1, "minutes": int(st.get("minutes") or 0), "poste": st.get("poste") or None,
                                         "yellow": int(st.get("yellow") or 0), "red": int(st.get("red") or 0),
                                         "xml_name": xname}
    return out


def _match_infos(m):
    """{nom XML en minuscules: (minutes, poste principal saisi ou None)}."""
    return {k: (v["minutes"], v["poste"]) for k, v in _match_infos_full(m).items()}


@app.route("/season/rucks")
def season_rucks():
    """Page Rucks de la saison : qualité des soutiens et des cartouches, cumulée sur les matchs sélectionnés."""
    return season_joueurs(seulement="rucks")


@app.route("/season/joueurs")
def season_joueurs(seulement=None):
    selected, ctx = _season_common("rucks" if seulement == "rucks" else "joueurs")
    tabs = _season_player_tables(selected)
    par80 = request.args.get("base") == "80"
    sans_minutes = []
    if par80:
        tabs, sans_minutes, _mn = _tables_par_80(tabs, selected)
        sans_minutes = [_joueur_nom_affiche(n, None) for n in sans_minutes]
    attack_table, defense_table = tabs["attack"], tabs["defense"]
    ruck_table, bilan_table = tabs["ruck"], tabs["bilan"]
    # Ordre : celui de la dernière composition saisie parmi les matchs sélectionnés (comme
    # sur la page d'un match), sinon l'ordre des boutons Sportscode, sinon alphabétique.
    ordered_names = None
    for m in reversed(selected):
        comp = m.get("composition") or []
        if any(comp):
            xml_players = {r["name"] for t in tabs.values() for r in t["rows"]}
            ordered_names = composition_ordered_names(comp, xml_players, m.get("row_order"))
            break
        if m.get("row_order") and ordered_names is None:
            ordered_names = m.get("row_order")
    player_cards = build_player_cards(bilan_table, attack_table, defense_table, ruck_table,
                                      ordered_names=ordered_names)
    # Classement par poste (piliers, talonneurs, 2e ligne, 3e ligne, charnière, centres,
    # ailiers / arrière) ; à poste égal, l'ordre ci-dessus est conservé (tri stable).
    poste_rang = {p: i for i, p in enumerate(("Pilier", "Talonneur", "2ème ligne", "3ème ligne",
                                              "Charnière", "Centre", "Ailier/Arrière"))}
    player_cards.sort(key=lambda c: poste_rang.get(_poste_effectif(c["name"]), len(poste_rang)))
    bilan_slide = _bilan_slide(player_cards, None, None, minutes_by_name=_season_minutes(selected))
    # Le nom mène à la fiche du joueur (toutes ses stats, sans les autres) quand elle existe : il lui faut des
    # minutes saisies. Les diapos de détail et d'activité reprennent ces lignes, donc le lien aussi.
    fiches = {j["name"].strip().casefold() for j in _notes_saison(selected)}
    for r, c in zip(bilan_slide["rows"], player_cards):
        r["number"] = None
        k = c["name"].strip().casefold()
        r["fiche"] = k if k in fiches else None
    detail_slides = _joueurs_detail_slides(bilan_slide, player_cards,
                                           {"attack": attack_table, "defense": defense_table, "ruck": ruck_table},
                                           specs=[RUCKS_SLIDE] if seulement == "rucks" else None)
    for sl in detail_slides:
        for r in sl["rows"]:
            r["number"] = None
    activity = compute_player_activity(_season_instances(selected))
    if par80:
        # Activité ramenée à 80 min (même facteur que les compteurs) ; l'équipe = moyenne par match.
        act_equipe = {q: sum((a.get(q) or 0) for a in activity.values()) / max(1, len(selected)) for q in ("0-20", "20-40", "40-60", "60-80")}
        activity = {n: {q: round((v or 0) * _facteur_80(_mn[n]), 2) for q, v in a.items()} for n, a in activity.items() if _mn.get(n)}
    activity_slide = _activity_slide(bilan_slide, player_cards, activity)
    for r in activity_slide["rows"]:
        r["number"] = None
    if par80:
        for r in activity_slide["rows"]:
            mn = _mn.get(r.get("name")) or 0
            r["per_min"] = _nbs(r["total"] / max(mn, 80)) if r["total"] and mn else None
        tt = sum(act_equipe.values())
        mx = max(act_equipe.values()) if tt else 0
        activity_slide["total"] = {"q": {q: round(v, 2) for q, v in act_equipe.items()}, "total": round(tt, 2),
                                   "pic": next((q for q, v in act_equipe.items() if v == mx), None) if tt else None}
    if par80:
        # Joueurs sous 80 min cumulées : valeurs « par 80 min » peu fiables, affichées grisées.
        peu = {r["nom"] for r in bilan_slide["rows"] if (r.get("minutes") or 0) < 80}
        for sl in [bilan_slide, activity_slide] + detail_slides:
            for r in sl["rows"]:
                r["lowmin"] = r.get("nom") in peu
    return render_template("season_joueurs.html", bilan_slide=bilan_slide, detail_slides=detail_slides,
                           activity_slide=activity_slide, player_baselines={}, seulement=seulement,
                           par80=par80, sans_minutes=sans_minutes, **ctx)


# ---- Comparateur de deux joueurs du même poste (radar) ---------------------------------
# Un axe = (clé, libellé, fonction(lignes joueur, base) -> valeur, sens). Sens : "hi" = plus
# c'est haut mieux c'est ; "lo" = à l'envers (discipline) ; "pct" = déjà un pourcentage.
# `base` = facteur de normalisation (80 / minutes jouées, ou 1 / nb de matchs sans minutes).
def _v(row, *keys):
    return sum((row or {}).get(k) or 0 for k in keys)


def _pct_choix(ruck, g_exp, p_exp, g_auto, p_auto, minimum=3):
    """% de réussite : descripteurs tagués à la main s'ils existent (au moins `minimum`
    actions), sinon réussite chronologique calculée par le parseur (touche / mêlée d'équipe
    rattachée au joueur)."""
    g, p = _v(ruck, g_exp), _v(ruck, p_exp)
    if g + p < minimum:
        g, p = _v(ruck, g_auto), _v(ruck, p_auto)
    return None if g + p < minimum else 100 * g / (g + p)


# Poste de comparaison -> profil du barème (page Notes) dont on reprend les attentes et les cibles.
COMPARE_PROFIL = {"Pilier": "Pilier", "Talonneur": "Talonneur", "2ème ligne": "2ème ligne", "3ème ligne": "3ème ligne aile",
                  "Charnière": "9", "Centre": "12-13", "Ailier/Arrière": "11-14"}


def _fusion_lignes(lignes):
    """Additionne les lignes d'un même joueur issues de plusieurs matchs (compteurs), puis
    recalcule les pourcentages à partir des totaux. Évite de refaire tout le calcul des
    tableaux pour chaque combinaison de matchs : chaque match n'est calculé qu'une fois."""
    lignes = [l for l in lignes if l]
    if not lignes:
        return None
    out = {}
    for l in lignes:
        for k, v in l.items():
            if k.endswith("_pct") or isinstance(v, bool) or not isinstance(v, (int, float)):
                continue
            out[k] = out.get(k, 0) + v
    def pct(num, den):
        return round(num / den * 100) if den else None
    out["contact_pct"] = pct(out.get("contact_plus", 0), out.get("contact_total", 0))
    out["passe_pct"] = pct(out.get("passe_plus", 0) + out.get("passe_neutre", 0), out.get("passe_total", 0))
    out["offload_pct"] = pct(out.get("offload_plus", 0) + out.get("offload_neutre", 0), out.get("offload_total", 0))
    made = out.get("plaquage_dominant", 0) + out.get("plaquage_neutre", 0) + out.get("plaquage_passif", 0)
    out["plaquage_pct"] = pct(made, out.get("plaquage_tentes", 0))
    if "plaquage_tentes" in out:
        out["plaquage_low_sample"] = out["plaquage_tentes"] < 3
    return out


def _compare_radar(selected, name_a, name_b, poste=None):
    import math
    infos = {m["id"]: _match_infos(m) for m in selected}
    # Tableaux joueurs calculés une seule fois par match : {id match: {type: {nom: ligne}}}
    par_match = {}
    for m in selected:
        t = _season_player_tables([m])
        par_match[m["id"]] = {k: {r["name"].strip().casefold(): r for r in tab["rows"]} for k, tab in t.items()}
    tous_noms = {r["name"] for m in selected for tab in par_match[m["id"]].values() for r in tab.values()}
    noms_par_cle = {n.strip().casefold(): n for n in tous_noms}
    memo = {}

    def cle(nom):
        return nom.strip().casefold()

    def matchs_au_poste(nom):
        """Matchs où le joueur a tenu ce poste : poste principal saisi sur la page Composition,
        à défaut son poste habituel."""
        out = []
        defaut = _poste_effectif(nom)  # une seule fois par joueur (rapprochement de noms coûteux)
        for m in selected:
            mn, p = infos[m["id"]].get(cle(nom), (0, None))
            if mn and (p or defaut) == poste:
                out.append(m)
        return out

    def donnees(nom):
        if cle(nom) not in memo:
            ms = matchs_au_poste(nom)
            minutes = sum(infos[m["id"]].get(cle(nom), (0, None))[0] for m in ms)
            by = {t: {cle(nom): _fusion_lignes([par_match[m["id"]][t].get(cle(nom)) for m in ms])}
                  for t in ("bilan", "attack", "defense", "ruck")}
            memo[cle(nom)] = (by, minutes, len(ms))
        return memo[cle(nom)]

    poste = poste or _poste_effectif(name_a) or _poste_effectif(name_b)
    profil = COMPARE_PROFIL.get(poste)
    da, db_ = donnees(name_a), donnees(name_b)
    ma, mb = da[1], db_[1]
    mode_80 = ma >= 40 and mb >= 40
    if not mode_80 or not profil:
        # Tout est ramené à 80 minutes de jeu : il faut les minutes (page Composition de chaque match).
        return {"manque_minutes": True, "minutes": (ma, mb), "poste": poste}
    bar = _bareme_courant()
    reglages = {c: r for c, r in bar[profil].items() if r[0] > 0 and c in bareme.CRITERES}
    attentes = [(nom, {c: p for c, p in crits.items() if c in reglages}) for nom, crits in bareme.PROFILS[profil]]
    attentes = [(nom, crits) for nom, crits in attentes if crits]
    # Référence : joueurs ayant tenu ce poste au moins 40 min (+ les deux comparés).
    pool = [nom for nom in tous_noms if donnees(nom)[1] >= 40 or cle(nom) in (cle(name_a), cle(name_b))]

    def evaluer(nom):
        """{critère: évaluation} + pénalités par 80 min, avec le calcul de la page Notes."""
        by, mn, _n = donnees(nom)
        rows = {t: by[t].get(cle(nom)) for t in by}
        ev = {c: bareme.evaluer_critere(c, r[1], r[2], rows, mn) for c, r in reglages.items()}
        pen = _v(rows.get("attack"), "penalite_off", "penalite_def", "penalite_autre") * 80 / mn
        return ev, pen

    evals = {nom: evaluer(nom) for nom in pool}

    def score_attente(ev, crits):
        tot = sum(p for c, p in crits.items() if ev[c]["score"] is not None)
        if not tot:
            return None
        return round(10 * sum(p * ev[c]["score"] for c, p in crits.items() if ev[c]["score"] is not None) / tot)

    def moyenne(valeurs):
        v = [x for x in valeurs if x is not None]
        return sum(v) / len(v) if v else None

    out_axes = []
    for nom_att, crits in attentes:
        sc = [score_attente(evals[n][0], crits) for n in (name_a, name_b)]
        out_axes.append({"key": nom_att, "label": nom_att, "scores": sc,
                         "moy_score": moyenne([score_attente(evals[n][0], crits) for n in pool])})
    # Discipline : pénalités concédées par 80 min (0 = 100, 3 ou plus = 0), hors barème car c'est un malus.
    def sc_disc(pen):
        return round(max(0, min(100, 100 * (1 - pen / 3))))
    out_axes.append({"key": "discipline", "label": "Discipline", "scores": [sc_disc(evals[n][1]) for n in (name_a, name_b)],
                     "moy_score": moyenne([sc_disc(evals[n][1]) for n in pool])})
    # Détail par critère (valeurs réelles, cible du poste et moyenne du poste).
    criteres = []
    for nom_att, crits in attentes:
        for c in sorted(crits, key=lambda c: -crits[c]):
            r = reglages[c]
            vals = [evals[n][0][c]["valeur"] for n in (name_a, name_b)]
            moy = moyenne([evals[n][0][c]["valeur"] for n in pool])
            kind = bareme.CRITERES[c][1]
            criteres.append({"attente": nom_att, "label": bareme.CRITERES[c][0], "type": kind, "vals": vals,
                             "moy": moy, "cible": r[1], "poids": r[0],
                             "scores": [evals[n][0][c]["score"] for n in (name_a, name_b)]})
    pen_vals = [evals[n][1] for n in (name_a, name_b)]
    criteres.append({"attente": "Discipline", "label": "Pénalités concédées (/80 min)", "type": "vol", "vals": pen_vals,
                     "moy": moyenne([evals[n][1] for n in pool]), "cible": 0, "poids": 0, "scores": [None, None]})
    # Lecture rapide : les attentes du club où chaque joueur est à 75 ou plus.
    profils = []
    for i in (0, 1):
        forts = sorted([a for a in out_axes[:-1] if a["scores"][i] is not None and a["scores"][i] >= 75],
                       key=lambda a: -a["scores"][i])
        profils.append([{"nom": a["label"], "score": a["scores"][i]} for a in forts])
    # Géométrie du radar (SVG calculé ici)
    n = len(out_axes)
    cx, cy, R = 300, 275, 215
    def pt(i, frac):
        ang = -math.pi / 2 + 2 * math.pi * i / n
        return round(cx + R * frac * math.cos(ang), 1), round(cy + R * frac * math.sin(ang), 1)
    def poly(cle_score, j=None):
        pts = [pt(i, ((a["scores"][j] if j is not None else a[cle_score]) or 0) / 100) for i, a in enumerate(out_axes)]
        return " ".join(f"{x},{y}" for x, y in pts)
    polys = [poly(None, 0), poly(None, 1)]
    poly_moy = poly("moy_score")
    for i, a in enumerate(out_axes):
        a["axis_end"] = pt(i, 1)
        lx, ly = pt(i, 1.12)
        a["label_pos"] = (lx, ly)
        # Libellé long : coupé en deux lignes sur « / » pour rester lisible sans réduire le radar.
        parts = a["label"].split(" / ")
        a["label_lines"] = [" / ".join(parts[:(len(parts) + 1) // 2]) + (" /" if len(parts) > 1 else "")] + \
                           ([" / ".join(parts[(len(parts) + 1) // 2:])] if len(parts) > 1 else [])
        a["anchor"] = "middle" if abs(lx - cx) < 20 else ("start" if lx > cx else "end")
        a["points"] = [pt(i, (a["scores"][j] or 0) / 100) for j in (0, 1)]
    rings = [" ".join(f"{x},{y}" for x, y in (pt(i, f) for i in range(n))) for f in (0.25, 0.5, 0.75, 1)]
    return {"poste": poste, "profil": profil, "axes": out_axes, "criteres": criteres, "polys": polys, "poly_moy": poly_moy,
            "rings": rings, "profils": profils, "mode": "par 80 min", "minutes": (ma, mb), "matchs": (da[2], db_[2]),
            "pool": len(pool), "cx": cx, "cy": cy}


# ---- Ce qui nous fait gagner ou perdre : critères du club, victoires vs défaites ---------
# (clé, libellé, unité, décimales, sens) — sens "hi" : plus c'est haut mieux c'est ; "lo" : l'inverse.
GP_CRITERES = [
    ("clics", "Clics", "", 1, "hi"),
    ("offloads", "Offloads", "", 1, "hi"),
    ("def_battus", "Défenseurs battus", "", 1, "hi"),
    ("plaquage_pct", "% au plaquage", " %", 1, "hi"),
    ("dominance", "Dominance au contact", " %", 1, "hi"),
    ("pts_entree", "Points / entrée (22)", "", 2, "hi"),
    ("discipline", "Discipline (pénalités concédées)", "", 1, "lo"),
    ("touches_pct", "% touches gagnées", " %", 1, "hi"),
    ("melees_pct", "% mêlées gagnées", " %", 1, "hi"),
    ("possession", "Possession", " %", 1, "hi"),
    ("occupation", "Occupation", " %", 1, "hi"),
    ("bip", "Ball in play (% du match)", " %", 0, "hi"),
    ("pts_encaisses", "Points concédés / match", "", 1, "lo"),
    ("pdb", "Ballons perdus", "", 1, "lo"),
    ("pts_poss", "Points par possession", "", 2, "hi"),
]


def _melees_pct_equipe(instances):
    """% de nos mêlées gagnées (codes « UBB Mêlées », groupe Conquête : Gagné / Perdu)."""
    g = p = 0
    for i in instances:
        if _normalize_tag(i.get("code_raw")) != "UBB MELEES":
            continue
        vals = {_normalize_tag(l.get("text")) for l in i.get("labels") or []
                if _normalize_tag(l.get("group")) in ("CONQUETE", "CONQUÊTE")}
        g += 1 if vals & {"GAGNE", "GAGNEE"} else 0
        p += 1 if vals & {"PERDU", "PERDUE"} else 0
    return round(100 * g / (g + p), 1) if (g + p) else None


def _gp_valeurs_match(m):
    """Les critères du club pour un match (None quand le match n'a pas l'info)."""
    ins = m["instances"]
    ov = compute_new_convention_overview(ins) or {}
    att = compute_bilan_attaque(ins) or {}
    dfn = compute_player_defense_table(ins).get("totals") or {}
    made = (dfn.get("plaquage_dominant", 0) + dfn.get("plaquage_neutre", 0) + dfn.get("plaquage_passif", 0))
    tentes = made + dfn.get("plaquage_rate", 0)
    disc = compute_team_discipline_counts(ins)
    return {
        "clics": att.get("clics") if att else None,
        "offloads": att.get("offloads") if att else None,
        "def_battus": att.get("plaquages_casses") if att else None,
        "plaquage_pct": round(100 * made / tentes, 1) if tentes else None,
        "dominance": att.get("dominants_pct") if att else None,
        "pts_entree": gold_points_par_entree_matchs([ins], "own"),
        "discipline": disc["own"] if disc else None,
        "touches_pct": (compute_touches_page(ins) or {}).get("pct"),
        "melees_pct": _melees_pct_equipe(ins),
        "possession": ((ov.get("possession") or {}).get("own_pct")),
        "occupation": ((ov.get("occupation") or {}).get("own_pct")),
        "bip": ((ov.get("ball_in_play") or {}).get("pct_match") or None),
        "pts_encaisses": _resolve_match_score(m)[1],
        **_cr_valeurs(m),
    }


def _cr_valeurs(m):
    """Ballons perdus et points par possession (lecture des possessions du compte rendu)."""
    x = compte_rendu._Match(m)
    pdb = len(x.ev[("own", "PDB")])
    return {"pdb": pdb if (pdb or x.poss) else None,
            "pts_poss": round(sum(p["pts"] for p in x.poss) / len(x.poss), 2) if x.poss else None}


# ---- Repère « vs saison » sur les pages d'un match -------------------------------------------
# Bouton « Comparer à la saison » (fil d'Ariane) : un petit repère coloré à côté de chaque chiffre,
# la moyenne des AUTRES matchs s'affiche au survol. Éteint par défaut pour garder le rapport lisible.
# clé -> (sens : True = plus haut c'est mieux, False = plus bas c'est mieux, décimales, suffixe)
VS_DEFS = {
    "att_essais": (True, 1, ""), "att_franchissements": (True, 1, ""), "att_contacts": (True, 0, ""),
    "att_dominants": (True, 0, " %"), "att_gla": (True, 0, " %"), "att_casses": (True, 1, ""),
    "att_offloads": (True, 1, ""), "att_passes": (True, 0, ""), "att_clics": (True, 1, ""),
    "zg_total": (True, 1, ""), "zg_perdus": (False, 1, ""), "zg_eff": (True, 0, " %"), "zg_ppe": (True, 2, ""),
    "def_essais": (False, 1, ""), "def_franchi": (False, 1, ""),
    "dz_entrees": (False, 1, ""), "dz_recup": (True, 1, ""), "dz_eff": (False, 0, " %"), "dz_ppe": (False, 2, ""),
    "touches_pct": (True, 0, " %"), "mel_off_pct": (True, 0, " %"), "mel_def_pct": (False, 0, " %"),
    "discipline": (False, 1, ""),
    # Zone Gold adverse (nos ballons récupérés chez eux = bon pour nous)
    "zga_total": (False, 1, ""), "zga_perdus": (True, 1, ""), "zga_eff": (False, 0, " %"), "zga_ppe": (False, 2, ""),
    # CSC (None = pas de jugement : plus de contests / de combats n'est ni bon ni mauvais en soi)
    "csc_ch_total": (None, 0, ""), "csc_ch_plus": (True, 0, ""),
    "csc_sn_reussis": (True, 0, ""), "csc_sn_total": (None, 0, ""), "csc_sn_minus": (False, 0, ""), "csc_sn_fautes": (False, 0, ""),
    "csc_co_total": (None, 0, ""), "csc_co_plus": (True, 0, ""), "csc_co_minus": (False, 0, ""),
    # Saisies à la main : seulement si le match a des données saisies
    "tir_total": (None, 1, ""), "tir_pct": (True, 0, " %"),
    "jap_total": (None, 1, ""), "jap_gain": (True, 0, " m"), "jap_gain_moy": (True, 0, " m"),
    "jap_rec_pct": (True, 0, " %"), "jap_susp": (True, 1, " s"),
}
VS_PREFIXE = {"poss_": (True, 0, " %")}   # Nos possessions : % de résultats positifs par tableau
VS_LABEL = {"poss_": "Réussite", "jap_rec_pct": "Ballons récupérés sur pression", "jap_susp": "Suspension moyenne",
            "tir_pct": "Réussite", "csc_sn_fautes": "Fautes"}


def _vs_valeurs(m):
    """Chiffres d'un match servant à la comparaison « vs saison » (None quand le match n'a pas l'info)."""
    ins = m["instances"] or []
    own_pts, adv_pts = _resolve_match_score(m)[:2]
    zg = compute_zone_gold_log(ins, own_points=own_pts, adverse_points=adv_pts,
                               overrides=(m.get("manual_stats") or {}).get("zone_gold"))
    gold = (zg or {}).get("own") or {}
    att = compute_bilan_attaque(ins) or {}
    dfn = compute_bilan_defense(ins, adverse_points=adv_pts, zone_gold=zg) or {}
    dz = dfn.get("zone_danger") or {}
    disc = compute_team_discipline_counts(ins)
    mel = compute_melees_page(ins)
    zga = (zg or {}).get("adverse") or {}
    csc = compute_csc(ins) or {}
    ch, sn, co = csc.get("chasseur") or {}, csc.get("sniper") or {}, csc.get("combattant") or {}
    ms = m.get("manual_stats") or {}
    tirs, jap = _tirs_saisis(ms), _jap_saisis(ms)
    gains = [0 if t["type"] == "DIR" else (t["y1"] - t["y2"]) * 110 for t in jap]
    pre = [t for t in jap if t["type"] == "PRE"]
    pre_res = [t for t in pre if t.get("res")]
    pre_sec = [t["sec"] for t in pre if t.get("sec") is not None]
    poss = {}
    for sec in compute_possession_board(ins, ms.get("possessions"), ms.get("touches")) or []:
        saisis = [r for r in sec["rows"] if (r["vals"].get("resultat") or "").strip() or r.get("tone")]
        poss["poss_" + sec["key"]] = round(100 * sum(1 for r in saisis if r.get("tone") == "pos") / len(saisis)) if saisis else None
    return {
        **poss,
        "zga_total": zga.get("total"), "zga_perdus": zga.get("ballons_perdus"),
        "zga_eff": zga.get("efficacite"), "zga_ppe": zga.get("points_par_entree"),
        "csc_ch_total": ch.get("total"), "csc_ch_plus": ch.get("plus"),
        "csc_sn_reussis": sn.get("reussis"), "csc_sn_total": sn.get("total_tentes"), "csc_sn_minus": sn.get("minus"),
        "csc_sn_fautes": sn.get("fautes"), "csc_co_total": co.get("total"), "csc_co_plus": co.get("plus"),
        "csc_co_minus": co.get("minus"),
        "tir_total": len(tirs) or None, "tir_pct": round(100 * sum(1 for t in tirs if t["ok"]) / len(tirs)) if tirs else None,
        "jap_total": len(jap) or None, "jap_gain": round(sum(gains)) if jap else None,
        "jap_gain_moy": round(sum(gains) / len(jap)) if jap else None,
        "jap_rec_pct": round(100 * sum(1 for t in pre_res if t["res"] == "REC") / len(pre_res)) if pre_res else None,
        "jap_susp": round(sum(pre_sec) / len(pre_sec), 1) if pre_sec else None,
        "att_essais": att.get("essais"), "att_franchissements": att.get("franchissements"),
        "att_contacts": att.get("contacts"), "att_dominants": att.get("dominants_pct"),
        "att_gla": att.get("gain_line_pct"), "att_casses": att.get("plaquages_casses"),
        "att_offloads": att.get("offloads"), "att_passes": att.get("passes"), "att_clics": att.get("clics"),
        "zg_total": gold.get("total"), "zg_perdus": gold.get("ballons_perdus"),
        "zg_eff": gold.get("efficacite"), "zg_ppe": gold.get("points_par_entree"),
        "def_essais": dfn.get("essais"), "def_franchi": dfn.get("franchissements"),
        "dz_entrees": dz.get("entrees"), "dz_recup": dz.get("ballons_recup"),
        "dz_eff": dz.get("efficacite"), "dz_ppe": dz.get("points_par_entree"),
        "touches_pct": (compute_touches_page(ins) or {}).get("pct"),
        "mel_off_pct": ((mel or {}).get("off") or {}).get("pct"), "mel_def_pct": ((mel or {}).get("def") or {}).get("pct"),
        "discipline": disc["own"] if disc else None,
    }


def _vs_contexte():
    """Valeurs du match affiché + de tous les autres matchs (calculées une fois par requête)."""
    ctx = getattr(g, "_vs_ctx", None)
    if ctx is not None:
        return ctx
    ctx = {"cur": None, "autres": []}
    mid = (request.view_args or {}).get("match_id")
    try:
        if mid:
            for m in _hors_amicaux(_season_context()[0]):
                if not m.get("instances"):
                    continue
                try:
                    v = _cached_result("vs", [m], lambda m=m: _vs_valeurs(m))
                except Exception:
                    # Un match aux données inhabituelles ne doit pas priver les autres de leur repère.
                    app.logger.exception("vs saison : match %s ignoré", m.get("id"))
                    continue
                if m["id"] == mid:
                    ctx["cur"] = v
                else:
                    ctx["autres"].append(v)
    except Exception:
        app.logger.exception("vs saison")
        ctx = {"cur": None, "autres": []}
    g._vs_ctx = ctx
    return ctx


def vs_saison(key, valeur=None):
    """Petit repère HTML « ▲ ▼ ● » d'un chiffre du match par rapport à la moyenne des autres matchs."""
    from markupsafe import Markup, escape
    ctx = _vs_contexte()
    defn = VS_DEFS.get(key) or next((d for pre, d in VS_PREFIXE.items() if key.startswith(pre)), None)
    if not defn or ctx["cur"] is None:
        return ""
    mieux, dec, suffixe = defn
    v = ctx["cur"].get(key) if valeur is None else valeur
    autres = [a[key] for a in ctx["autres"] if a.get(key) is not None]
    if v is None or len(autres) < 2:
        return ""
    n = len(autres)
    moy = sum(autres) / n
    if n >= 5:
        sd = (sum((x - moy) ** 2 for x in autres) / n) ** 0.5
        tol = max(sd, 10 ** -dec / 2)
    else:
        tol = max(0.1 * abs(moy), 0.5 if dec == 0 else 10 ** -dec)
    ecart = v - moy
    if abs(ecart) <= tol:
        cls, signe = "flat", "●"
    elif mieux is None:
        cls, signe = "flat", ("▲" if ecart > 0 else "▼")
    else:
        cls, signe = ("up" if (ecart > 0) == mieux else "down"), ("▲" if ecart > 0 else "▼")
    rang = 1 + sum(1 for x in autres if (x > v if mieux else x < v))
    rang_txt = "1er" if rang == 1 else f"{rang}e"
    fm = lambda x: _fmt_fr(x, dec, suffixe)
    lib = VS_LABEL.get(key) or next((l for pre, l in VS_LABEL.items() if pre.endswith("_") and key.startswith(pre)), "")
    titre = (f"{lib} · " if lib else "") + f"Saison : {fm(moy)} (moyenne des {n} autres matchs) · ce match : {fm(v)} · {rang_txt} sur {n + 1}"
    return Markup(f'<span class="vs vs-{cls}" title="{escape(titre)}">{signe}</span>')


def vs_saison_json(*cles):
    """{clé: HTML du repère} pour les pages dont les chiffres sont dessinés en JavaScript (tirs, jeu au pied)."""
    from markupsafe import Markup
    return Markup(json.dumps({c: str(vs_saison(c)) for c in cles}).replace("</", "<\\/"))


app.jinja_env.globals["vs"] = vs_saison
app.jinja_env.globals["vs_json"] = vs_saison_json


GP_CIBLES_DEFAUT = {"offloads": 13, "def_battus": 18,  # cibles déjà fixées par le staff (bilan attaque)
                    "pts_encaisses": 22,               # objectif du club : 22 points encaissés maximum
                    "pdb": 22}                         # objectif du club : 22 ballons perdus maximum
GP_MIN_PAR_ISSUE = 3   # victoires ET défaites minimum avant d'afficher un verdict


def _gp_cibles():
    cibles = dict(GP_CIBLES_DEFAUT)
    for r in get_db().execute("SELECT critere, valeur FROM gp_cibles").fetchall():
        cibles[r["critere"]] = r["valeur"]
    return cibles


def _pearson(xs, ys):
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sx = sum((x - mx) ** 2 for x in xs) ** 0.5
    sy = sum((y - my) ** 2 for y in ys) ** 0.5
    if not sx or not sy:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)


def _gagner_perdre(selected, cibles=None):
    return _cached_result("gp", selected, lambda: _gagner_perdre_calc(selected, cibles), extra=repr(sorted((cibles or {}).items())))


def _gagner_perdre_calc(selected, cibles=None):
    cibles = cibles or {}
    matchs = []
    for m in selected:
        own, adv = _resolve_match_score(m)[:2]
        if own is None or adv is None:
            res, marge = None, None
        else:
            res = "V" if own > adv else ("D" if own < adv else "N")
            marge = own - adv
        matchs.append({"id": m["id"], "opponent": m.get("opponent") or "?", "date": m.get("match_date"),
                       "own": own, "adv": adv, "res": res, "marge": marge, "vals": _gp_valeurs_match(m)})
    avec_res = [x for x in matchs if x["res"] in ("V", "D")]
    nb_v = sum(1 for x in avec_res if x["res"] == "V")
    nb_d = len(avec_res) - nb_v
    fiable = nb_v >= GP_MIN_PAR_ISSUE and nb_d >= GP_MIN_PAR_ISSUE
    crit = []
    for key, label, unite, dec, sens in GP_CRITERES:
        pts = [{"opponent": x["opponent"], "res": x["res"], "val": x["vals"][key], "marge": x["marge"]}
               for x in matchs if x["vals"][key] is not None and x["res"] is not None]

        def moy(r):
            v = [p["val"] for p in pts if p["res"] == r]
            return sum(v) / len(v) if v else None
        mv, md = moy("V"), moy("D")
        rel = verdict = None
        if mv is not None and md is not None:
            ref = max(abs(mv), abs(md))
            r_ = ((mv - md) / ref) if ref else 0
            rel = r_ if sens == "hi" else -r_      # > 0 : meilleur quand on gagne
            if fiable:
                verdict = "differencie" if rel >= 0.15 else ("inverse" if rel <= -0.15 else "proche")
            else:
                verdict = "tendance"
        # Lien avec l'écart de score (tous les matchs, nuls compris) : r de Pearson, ≥ 5 matchs.
        lie = [(p["val"], p["marge"]) for p in pts if p["marge"] is not None]
        r_marge = _pearson([a for a, _ in lie], [b for _, b in lie]) if len(lie) >= 5 else None
        if r_marge is not None and sens == "lo":
            r_marge = -r_marge  # lecture unifiée : > 0 = « mieux quand l'écart est favorable »
        # Objectif du club : atteint / raté, et résultat des matchs dans chaque cas.
        cible = cibles.get(key)
        obj = None
        if cible is not None:
            ok = [p for p in pts if (p["val"] >= cible if sens == "hi" else p["val"] <= cible)]
            ko = [p for p in pts if p not in ok]
            def vd(lst):
                return {"n": len(lst), "v": sum(1 for p in lst if p["res"] == "V"),
                        "d": sum(1 for p in lst if p["res"] == "D")}
            obj = {"cible": cible, "atteint": vd(ok), "rate": vd(ko)}
        crit.append({"key": key, "label": label, "unite": unite, "dec": dec, "sens": sens,
                     "moy_v": mv, "moy_d": md, "verdict": verdict, "rel": rel, "pts": pts,
                     "r_marge": r_marge, "obj": obj})
    classement = sorted([c for c in crit if c["rel"] is not None], key=lambda c: -c["rel"])
    return {"matchs": matchs, "nb_v": nb_v, "nb_d": nb_d, "criteres": crit, "classement": classement,
            "fiable": fiable, "min_par_issue": GP_MIN_PAR_ISSUE,
            "nb_nuls": sum(1 for x in matchs if x["res"] == "N"),
            "sans_score": [x for x in matchs if x["res"] is None]}


# ---- Style de jeu (remplace « Gagner / Perdre » dans le menu) ----------------------------------

STYLE_QUARTS = ["0-20", "20-40", "40-60", "60-80"]


def _style_match(m):
    """Chiffres d'un match pour la page « Style de jeu » : score, points par quart, ballons perdus et gagnés
    (par type), coups de pied, pénalités concédées (par type et par quart), duels aériens."""
    ins = m["instances"]
    adv = _detect_adverse_token(ins) or "ADV"
    own, opp = _resolve_match_score(m)[:2]
    pq = {s: (compute_points_par_quart(ins, s) or {}) for s in ("own", "adverse")}
    out = {"id": m["id"], "opponent": m.get("opponent") or "?", "date": m.get("match_date"),
           "venue": (m.get("venue") or "")[:3].lower(), "own": own, "adv": opp,
           "pts": {s: {q: pq[s].get(q, 0) for q in STYLE_QUARTS} for s in pq},
           "pdb": {"own": {}, "adv": {}}, "pied": {"own": dict.fromkeys(STYLE_QUARTS, 0), "adv": dict.fromkeys(STYLE_QUARTS, 0)},
           "pen": {}, "pen_q": dict.fromkeys(STYLE_QUARTS, 0), "pen_adv": 0}
    adv_n = _normalize_tag(adv)
    for i in ins:
        toks = _normalize_tag(i.get("code_raw")).split()
        if len(toks) < 2:
            continue
        side = "own" if toks[0] == "UBB" else ("adv" if toks[0] == adv_n or toks[0] in ("ADV", "ADVERSE") else None)
        if not side:
            continue
        cat = " ".join(toks[1:])
        labels = i.get("labels") or []
        quart = next((l.get("text") for l in labels if _normalize_tag(l.get("group")) == "CHRONO" and l.get("text") in STYLE_QUARTS), None)
        if cat == "PDB":
            types = [l.get("text") for l in labels if _normalize_tag(l.get("group")) == "TYPE DE BP"] or ["Non précisé"]
            for t in types:
                out["pdb"][side][t] = out["pdb"][side].get(t, 0) + 1
        elif cat == "JEU AU PIED" and quart:
            out["pied"][side][quart] += 1
        elif cat == "DISCIPLINES":
            if side == "adv":
                out["pen_adv"] += 1
                continue
            types = [l.get("text") for l in labels if _normalize_tag(l.get("group")) == "DISCIPLINES"] or ["Non précisé"]
            for t in types:
                out["pen"][t] = out["pen"].get(t, 0) + 1
            if quart:
                out["pen_q"][quart] += 1
    rk = compute_player_ruck_table(ins).get("rows") or []
    out["aer"] = {k: sum(_v(r, "duels_aer_" + k) for r in rk) for k in ("plus", "neutre", "moins")}
    return out


def _style_de_jeu(selected):
    return _cached_result("style", selected, lambda: _style_de_jeu_calc(selected))


def _style_de_jeu_calc(selected):
    ms = sorted((_style_match(m) for m in selected), key=lambda x: (x["date"] or "9999", x["id"]))
    n = len(ms) or 1
    for x in ms:
        x["marge"] = (x["own"] - x["adv"]) if (x["own"] is not None and x["adv"] is not None) else None
    quarts = [{"q": q, "own": sum(x["pts"]["own"][q] for x in ms), "adv": sum(x["pts"]["adverse"][q] for x in ms)} for q in STYLE_QUARTS]
    for r in quarts:
        r["net"] = r["own"] - r["adv"]
    tot_own, tot_adv = sum(r["own"] for r in quarts), sum(r["adv"] for r in quarts)
    h1 = (quarts[0]["own"] + quarts[1]["own"], quarts[0]["adv"] + quarts[1]["adv"])
    h2 = (quarts[2]["own"] + quarts[3]["own"], quarts[2]["adv"] + quarts[3]["adv"])

    def agrege(cle):
        tot = {}
        for x in ms:
            for t, k in x["pdb"][cle].items():
                tot[t] = tot.get(t, 0) + k
        return sorted(tot.items(), key=lambda kv: -kv[1])
    pdb_own, pdb_adv = agrege("own"), agrege("adv")
    pied = {s: [{"q": q, "n": sum(x["pied"][s][q] for x in ms)} for q in STYLE_QUARTS] for s in ("own", "adv")}
    pen = {}
    for x in ms:
        for t, k in x["pen"].items():
            pen[t] = pen.get(t, 0) + k
    pen_l = sorted(pen.items(), key=lambda kv: -kv[1])
    pen_q = [{"q": q, "n": sum(x["pen_q"][q] for x in ms)} for q in STYLE_QUARTS]
    aer = {k: sum(x["aer"][k] for x in ms) for k in ("plus", "neutre", "moins")}
    obs = {}
    # Lecture automatique : phrases courtes, chiffrées, sans rien inventer.
    if tot_own or tot_adv:
        p2o = round(100 * h2[0] / tot_own) if tot_own else None
        p2a = round(100 * h2[1] / tot_adv) if tot_adv else None
        t = []
        if p2o is not None:
            t.append(f"{p2o} % de nos points sont marqués en 2e mi-temps")
        if p2a is not None:
            t.append(f"{p2a} % des points encaissés le sont en 2e mi-temps")
        obs["score"] = " · ".join(t) + "."
        pire = min(quarts, key=lambda r: r["net"])
        if pire["net"] < 0:
            obs["score"] += f" Tranche la plus difficile : {pire['q']} min ({pire['net']:+d})."
    k_o, k_a = sum(r["n"] for r in pied["own"]), sum(r["n"] for r in pied["adv"])
    if k_o or k_a:
        obs["pied"] = f"{round(k_o / n, 1)} coups de pied par match pour nous, {round(k_a / n, 1)} pour l'adversaire."
    if pdb_own or pdb_adv:
        po, pa = sum(k for _t, k in pdb_own), sum(k for _t, k in pdb_adv)
        obs["pdb"] = f"{round(po / n, 1)} ballons perdus par match, {round(pa / n, 1)} ballons gagnés sur les pertes adverses."
    if pen_l:
        obs["pen"] = f"{round(sum(pen.values()) / n, 1)} pénalités concédées par match ; la plus fréquente : {pen_l[0][0].lower()} ({pen_l[0][1]})."
    return {"matchs": ms, "nb": len(ms), "quarts": quarts, "tot": (tot_own, tot_adv), "h1": h1, "h2": h2,
            "pdb_own": pdb_own, "pdb_adv": pdb_adv, "pied": pied, "pen": pen_l, "pen_q": pen_q, "aer": aer, "obs": obs,
            "pied_items": {s: [(r["q"], r["n"]) for r in pied[s]] for s in pied},
            "pen_q_items": [(r["q"], r["n"]) for r in pen_q],
            "pen_pic": max(pen_q, key=lambda r: r["n"]) if pen_q else None}


@app.route("/season/style-de-jeu")
def season_style():
    """Fusionné dans le Bilan saison (anciens liens redirigés, sélection de matchs conservée)."""
    return redirect(url_for("season_bilan", m=request.args.getlist("m")))


# Critères du tableau de bord du Bilan saison : ceux du club, sauf le Ball in play (temps de jeu effectif),
# que l'équipe ne maîtrise pas — pas d'objectif dessus (demande de Téo).
# Points par possession : remplacé dans le tableau de bord par les points concédés (demande de Téo).
CR_CRITERES = [c for c in GP_CRITERES if c[0] not in ("bip", "pts_poss")]


def _cr_tableau(selected, reference, cibles, mode_match, pooled=None, ref_pooled=None):
    """Tableau de bord : chaque critère du club, sa valeur, l'objectif (s'il est fixé), la tendance
    match par match, et 3 points forts / 3 axes de travail tirés automatiquement.
    mode_match : `selected` = le match ; `reference` = tous les matchs (moyenne de comparaison)."""
    def vals(ms):
        return [(m, _gp_valeurs_match(m)) for m in sorted(ms, key=lambda m: (m.get("match_date") or "9999", m["id"]))]
    sel = _cached_result("cr_vals", selected, lambda: vals(selected), copy_result=False)
    ref = _cached_result("cr_vals", reference, lambda: vals(reference), copy_result=False)
    lignes = []
    for key, label, unite, dec, sens in CR_CRITERES:
        serie = [(m.get("opponent") or "?", v[key]) for m, v in ref if v.get(key) is not None]
        pts = [v[key] for _m, v in sel if v.get(key) is not None]
        if not pts:
            continue
        val = sum(pts) / len(pts)
        # Points / possession : total des points ÷ total des possessions (comme le compte rendu),
        # plutôt que la moyenne des ratios de chaque match.
        if not mode_match and (pooled or {}).get(key) is not None:
            val = pooled[key]
        moy_ref = (sum(x for _o, x in serie) / len(serie)) if serie else None
        if (ref_pooled or {}).get(key) is not None:
            moy_ref = ref_pooled[key]
        cible = cibles.get(key)
        signe = 1 if sens == "hi" else -1
        statut, ecart = None, None
        if cible is not None:
            ecart = signe * (val - cible) / (abs(cible) or 1)
            statut = "ok" if ecart >= 0 else ("proche" if ecart >= -0.10 else "ko")
        tend = None
        if not mode_match:
            serie_sel = [v[key] for _m, v in sel if v.get(key) is not None]
            if len(serie_sel) >= 3:
                avant, fin = serie_sel[:-2], serie_sel[-2:]
                a, b = sum(avant) / len(avant), sum(fin) / len(fin)
                rel = signe * (b - a) / (abs(a) or 1)
                tend = "mieux" if rel > 0.05 else ("moins" if rel < -0.05 else "stable")
            serie = [(m.get("opponent") or "?", v[key]) for m, v in sel if v.get(key) is not None]
        comp = None
        if mode_match and moy_ref is not None:
            rel = signe * (val - moy_ref) / (abs(moy_ref) or 1)
            comp = "mieux" if rel > 0.05 else ("moins" if rel < -0.05 else "stable")
        # Score pour classer forces / axes : l'objectif d'abord, sinon l'écart à la moyenne (match)
        # ou la tendance (saison).
        if ecart is not None:
            score = ecart
        elif mode_match and moy_ref:
            score = signe * (val - moy_ref) / (abs(moy_ref) or 1)
        elif tend:
            score = {"mieux": 0.05, "moins": -0.05, "stable": 0}[tend]
        else:
            score = None
        mx = max([abs(x) for _o, x in serie] or [1]) or 1
        lignes.append({"key": key, "label": label, "unite": unite, "dec": dec, "sens": sens, "val": val, "cible": cible,
                       "statut": statut, "tend": tend, "comp": comp, "moy_ref": moy_ref, "score": score,
                       "serie": [(o, x, round(100 * abs(x) / mx)) for o, x in serie]})
    classes = [l for l in lignes if l["score"] is not None]
    forces = sorted([l for l in classes if l["score"] > 0], key=lambda l: -l["score"])[:3]
    axes = sorted([l for l in classes if l["score"] < 0], key=lambda l: l["score"])[:3]
    return {"lignes": lignes, "forces": forces, "axes": axes, "nb_cibles": sum(1 for l in lignes if l["cible"] is not None)}


def _possessions_reussite(selected):
    """Bilan saison des tableaux « Nos possessions » : par type d'action, nombre d'actions, résultats saisis et
    part de résultats positifs (essai ou pénalité pour) = pourcentage de réussite."""
    tot = {k: {"titre": t, "n": 0, "saisis": 0, "pos": 0, "neg": 0, "neu": 0} for k, t, _c in POSSESSION_BOARD}
    par_match = []
    for m in selected:
        board = compute_possession_board(m.get("instances") or [], (m.get("manual_stats") or {}).get("possessions"),
                                         (m.get("manual_stats") or {}).get("touches")) or []
        ligne = {"id": m["id"], "date": m.get("match_date"), "opponent": m.get("opponent") or "?", "sec": {}}
        for sec in board:
            d = tot[sec["key"]]
            mm = {"n": 0, "saisis": 0, "pos": 0}
            for r in sec["rows"]:
                d["n"] += 1; mm["n"] += 1
                if (r["vals"].get("resultat") or "").strip() or r.get("tone"):
                    d["saisis"] += 1; mm["saisis"] += 1
                    tone = r.get("tone") or "neu"
                    d[tone if tone in ("pos", "neg", "neu") else "neu"] += 1
                    if tone == "pos":
                        mm["pos"] += 1
            ligne["sec"][sec["key"]] = mm
        par_match.append(ligne)
    lignes = []
    for k, _t, _c in POSSESSION_BOARD:
        d = tot[k]
        d["pct"] = round(100 * d["pos"] / d["saisis"]) if d["saisis"] else None
        d["key"] = k
        lignes.append(d)
    n = sum(d["n"] for d in lignes)
    sa = sum(d["saisis"] for d in lignes)
    po = sum(d["pos"] for d in lignes)
    return {"lignes": lignes, "n": n, "saisis": sa, "pos": po, "pct": round(100 * po / sa) if sa else None,
            "par_match": par_match}


def _cr_render(selected, reference, mode_match, ctx):
    cr = _cached_result("compte_rendu", selected, lambda: compte_rendu.compte_rendu(selected))
    cibles = _gp_cibles()
    ref_pooled = None
    if mode_match:
        cr_ref = _cached_result("compte_rendu", reference, lambda: compte_rendu.compte_rendu(reference))
        ref_pooled = {"pts_poss": cr_ref["pts_par_poss"]}
    tb = _cr_tableau(selected, reference, cibles, mode_match,
                     pooled={"pts_poss": cr["pts_par_poss"]}, ref_pooled=ref_pooled)
    return render_template("bilan_saison.html", cr=cr, tb=tb, cibles=cibles, criteres=CR_CRITERES, mode_match=mode_match,
                           bandes=compte_rendu.BANDES, issues_noms=compte_rendu.ISSUES, sj=_style_de_jeu(selected),
                           radar=_radar_equipe(selected, cr),
                           pen_joueurs=[dict(p, nom=_joueur_nom_affiche(p["name"])) for p in _discipline_joueurs_saison(selected)][:8],
                           **ctx)


# ---- Radar d'équipe (Bilan saison · Notre profil) --------------------------------------------
# Mêmes 16 indicateurs et mêmes 4 familles que le profil d'équipe du staff (radar « Team profile »).
# Pas de base de données de championnat : chaque axe va d'un plancher (centre) à un plafond (bord)
# fixés ici, et la valeur réelle est écrite sur le point. Plus le point est loin du centre, mieux c'est.
# (clé, libellé, famille, plancher, plafond, décimales, unité, équivalent dans le profil du staff)
RADAR_EQUIPE = [
    ("casses_porteur", "Plaquages cassés / porteur", "Attaque", 0, 0.35, 2, "", "Tackle breaks / carry"),
    ("ligne_avantage", "Ligne d'avantage gagnée", "Attaque", 0, 60, 0, " %", "PCM / carry (mètres après contact non codés) — codes « UBB GLA », peu nombreux"),
    ("dominance", "Contacts dominants", "Attaque", 0, 60, 0, " %", "% DVD"),
    ("pts_entree", "Points / entrée (22)", "Attaque", 1, 3, 2, "", "PPR ratio"),
    ("franchi_subis", "Franchissements subis / match", "Défense", 8, 0, 1, "", "Opp ruck speed (non codée)"),
    ("plaquage_pct", "Plaquages réussis", "Défense", 60, 100, 0, " %", "% tackle success"),
    ("pts_entree_adv", "Points encaissés / entrée adverse", "Défense", 3, 1, 2, "", "PPR ratio against"),
    ("grattages", "Ballons arrachés (grattage, interception) / match", "Défense", 0, 12, 1, "", "Jackals / game"),
    ("jap_qualite", "Jeu au pied de qualité (+)", "Jeu au pied", 20, 80, 0, " %", "% attacking kick"),
    ("aeriens", "Duels aériens gagnés", "Jeu au pied", 20, 90, 0, " %", "% aerial battle win"),
    ("renvois", "Renvois récupérés", "Jeu au pied", 0, 30, 0, " %", "% contestable kick (non codé)"),
    ("occupation", "Occupation", "Jeu au pied", 30, 70, 0, " %", "Kick meter difference (non codée)"),
    ("touches", "Touches gagnées", "Conquête", 50, 100, 0, " %", "Lineout win"),
    ("touches_volees", "Touches adverses perdues / match", "Conquête", 0, 4, 1, "", "Lineout steal (vols non distingués des autres touches perdues)"),
    ("melees", "Mêlées gagnées", "Conquête", 50, 100, 0, " %", "Efficient maul (non codé)"),
    ("pen_melee", "Balance pénalités mêlée / match", "Conquête", -3, 3, 1, "", "Pen balance scrum"),
]
RADAR_FAMILLES = [("Attaque", "#4a0f2a"), ("Conquête", "#d7aeba"), ("Jeu au pied", "#b8869a"), ("Défense", "#7a2f4e")]


def _radar_equipe_valeurs(selected, cr):
    def moy(lst):
        lst = [x for x in lst if x is not None]
        return sum(lst) / len(lst) if lst else None

    def ratio(a, b, k=1):
        return k * a / b if b else None
    from collections import Counter
    tot = Counter()
    gl, occ, tch, mel, adv_pe, franchi = [], [], [], [], [], []
    for m in selected:
        ins = m["instances"] or []
        att = compute_bilan_attaque(ins) or {}
        tot["casses"] += att.get("plaquages_casses") or 0
        tot["contacts"] += att.get("contacts") or 0
        tot["dominants"] += att.get("dominants") or 0
        gl.append(att.get("gain_line_pct"))
        d = compute_player_defense_table(ins).get("totals") or {}
        tot["made"] += d.get("plaquage_dominant", 0) + d.get("plaquage_neutre", 0) + d.get("plaquage_passif", 0)
        tot["rate"] += d.get("plaquage_rate", 0)
        tot["recup"] += d.get("ballons_recuperes", 0)
        r = (compute_player_ruck_table(ins) or {}).get("totals") or {}
        for k in ("jap_plus", "jap_neutre", "jap_moins", "duels_aer_plus", "duels_aer_neutre", "duels_aer_moins",
                  "melee_off_obtenue", "melee_def_obtenue", "melee_off_penalisee", "melee_def_penalisee"):
            tot[k] += r.get(k, 0)
        v = _gp_valeurs_match(m)
        occ.append(v.get("occupation")); tch.append(v.get("touches_pct")); mel.append(v.get("melees_pct"))
        g = (compute_zone_gold_log(ins) or {}).get("adverse") or {}
        adv_pe.append(g.get("points_par_entree"))
        bd = compute_bilan_defense(ins) or {}
        franchi.append(bd.get("franchissements"))
        adv = _normalize_tag(_detect_adverse_token(ins) or "ADV")
        tot["volees"] += sum(1 for i in ins if _normalize_tag(i.get("code_raw")) == adv + " TOUCHES"
                             and any(_normalize_tag(l.get("text")) in ("PERDU", "PERDUE") for l in i.get("labels") or []))
    nb = len(selected) or 1
    jap = tot["jap_plus"] + tot["jap_neutre"] + tot["jap_moins"]
    aer = tot["duels_aer_plus"] + tot["duels_aer_neutre"] + tot["duels_aer_moins"]
    ap = cr["apres"]
    return {
        "casses_porteur": ratio(tot["casses"], tot["contacts"]),
        "ligne_avantage": moy(gl),
        "dominance": ratio(tot["dominants"], tot["contacts"], 100),
        "pts_entree": cr["gold"]["pts_entree"],
        "franchi_subis": moy(franchi),
        "plaquage_pct": ratio(tot["made"], tot["made"] + tot["rate"], 100),
        "pts_entree_adv": moy(adv_pe),
        "grattages": tot["recup"] / nb,
        "jap_qualite": ratio(tot["jap_plus"], jap, 100),
        "aeriens": ratio(tot["duels_aer_plus"], aer, 100),
        "renvois": ratio(cr["renvois"]["recup"], cr["renvois"]["n"], 100),
        "occupation": moy(occ),
        "touches": moy(tch),
        "touches_volees": tot["volees"] / nb,
        "melees": moy(mel),
        "pen_melee": (tot["melee_off_obtenue"] + tot["melee_def_obtenue"] - tot["melee_off_penalisee"] - tot["melee_def_penalisee"]) / nb,
    }


def _radar_equipe(selected, cr):
    """Géométrie SVG du radar d'équipe + lecture par famille (meilleur / moins bon axe)."""
    import math
    vals = _cached_result("radar_equipe", selected, lambda: _radar_equipe_valeurs(selected, cr))
    n = len(RADAR_EQUIPE)
    cx = cy = 260
    R = 175
    axes = []
    for k, (key, label, fam, lo, hi, dec, unite, staff) in enumerate(RADAR_EQUIPE):
        a = -math.pi / 2 + 2 * math.pi * (k + 0.5) / n
        v = vals.get(key)
        sc = None if v is None else max(0.0, min(1.0, (v - lo) / (hi - lo)))
        r = R * (sc if sc is not None else 0)
        lx, ly = cx + (R + 40) * math.cos(a), cy + (R + 40) * math.sin(a) + (-6 if math.sin(a) < -0.9 else (8 if math.sin(a) > 0.9 else 0))
        axes.append({"key": key, "label": label, "fam": fam, "val": v, "score": sc, "dec": dec, "unite": unite,
                     "lo": lo, "hi": hi, "staff": staff,
                     "end": (round(cx + R * math.cos(a), 1), round(cy + R * math.sin(a), 1)),
                     "pt": (round(cx + r * math.cos(a), 1), round(cy + r * math.sin(a), 1)),
                     "lab": (round(lx, 1), round(ly, 1)),
                     # Jamais centré : les deux axes proches du haut (et du bas) partent chacun de leur côté.
                     "anchor": "start" if math.cos(a) > 0 else "end"})
    rings = []
    for f in (0.25, 0.5, 0.75, 1):
        rings.append(round(R * f, 1))
    # Arcs de famille autour du radar (4 axes consécutifs par famille).
    arcs = []
    for i, (fam, col) in enumerate(RADAR_FAMILLES):
        idx = [k for k, ax in enumerate(RADAR_EQUIPE) if ax[2] == fam]
        a0 = -math.pi / 2 + 2 * math.pi * idx[0] / n
        a1 = -math.pi / 2 + 2 * math.pi * (idx[-1] + 1) / n
        ro, ri = R + 26, R + 4
        p = lambda rr, aa: f"{cx + rr * math.cos(aa):.1f},{cy + rr * math.sin(aa):.1f}"
        d = (f"M{p(ro, a0)} A{ro},{ro} 0 0 1 {p(ro, a1)} L{p(ri, a1)} A{ri},{ri} 0 0 0 {p(ri, a0)} Z")
        am = (a0 + a1) / 2
        # Nom de la famille écrit dans l'anneau (comme le profil du staff) : chemin dans le sens de lecture —
        # horaire en haut (lettres vers l'extérieur), anti-horaire en bas (lettres vers le centre).
        if math.sin(am) < 0:
            rt = ri + 7
            texte = f"M{p(rt, a0)} A{rt},{rt} 0 0 1 {p(rt, a1)}"
        else:
            rt = ro - 7
            texte = f"M{p(rt, a1)} A{rt},{rt} 0 0 0 {p(rt, a0)}"
        clair = fam in ("Conquête", "Jeu au pied")
        arcs.append({"fam": fam, "col": col, "d": d, "texte": texte, "id": f"rd-fam-{i}",
                     "txtcol": "#3a0d1f" if clair else "#ffffff"})
    poly = " ".join(f"{ax['pt'][0]},{ax['pt'][1]}" for ax in axes)
    lecture = []
    for fam, col in RADAR_FAMILLES:
        lst = [ax for ax in axes if ax["fam"] == fam and ax["score"] is not None]
        if not lst:
            continue
        best = max(lst, key=lambda ax: ax["score"])
        worst = min(lst, key=lambda ax: ax["score"])
        moyen = sum(ax["score"] for ax in lst) / len(lst)
        # On ne nomme un « point fort » qu'au-dessus du milieu de l'échelle, et un « à travailler » qu'en dessous.
        lecture.append({"fam": fam, "col": col, "best": best if best["score"] >= 0.5 else None,
                        "worst": worst if (worst is not best and worst["score"] < 0.5) else None,
                        "niveau": round(100 * moyen)})
    return {"axes": axes, "rings": rings, "arcs": arcs, "poly": poly, "cx": cx, "cy": cy, "R": R, "lecture": lecture}


@app.route("/season/bilan")
def season_bilan():
    """Bilan saison : l'ancien « Compte rendu » et l'ancien « Style de jeu » réunis sur une page."""
    selected, ctx = _season_common("bilan")
    return _cr_render(selected, selected, False, ctx)


@app.route("/season/compte-rendu")
def season_compte_rendu():
    return redirect(url_for("season_bilan", m=request.args.getlist("m")))


@app.route("/match/<int:match_id>/compte-rendu")
def match_compte_rendu(match_id):
    return redirect(url_for("season_bilan"))


@app.route("/season/gagner-perdre")
def season_gagner_perdre():
    selected, ctx = _season_common("gagner_perdre")
    cibles = _gp_cibles()
    return render_template("season_gagner_perdre.html", gp=_gagner_perdre(selected, cibles), fmt=_avg_fmt,
                           cibles=cibles, **ctx)


@app.route("/season/gagner-perdre/cibles", methods=["POST"])
@admin_required
def season_gagner_perdre_cibles():
    db = get_db()
    for key, *_rest in GP_CRITERES:
        raw = (request.form.get(f"cible_{key}") or "").strip().replace(",", ".")
        if not raw:
            db.execute("DELETE FROM gp_cibles WHERE critere = %s", (key,))
            continue
        try:
            val = float(raw)
        except ValueError:
            continue
        db.execute("""INSERT INTO gp_cibles (critere, valeur) VALUES (%s, %s)
                      ON CONFLICT (critere) DO UPDATE SET valeur = EXCLUDED.valeur""", (key, val))
    db.commit()
    flash("Objectifs enregistrés.", "success")
    nxt = request.form.get("next") or ""
    if nxt.startswith("/") and not nxt.startswith("//"):
        return redirect(nxt)
    return redirect(url_for("season_gagner_perdre", m=request.form.getlist("m")))


# ---- Notes des joueurs (barème par poste, note sur 10) ---------------------------------------

PPID_VERS_PROFIL = {"Pilier": "Pilier", "Talon": "Talonneur", "2L": "2ème ligne", "3LC": "3ème ligne centre",
                    "3LA": "3ème ligne aile", "9": "9", "10": "10", "12-13": "12-13", "11-14": "11-14", "15": "15"}
PROFIL_PAR_DEFAUT = {"Pilier": "Pilier", "Talonneur": "Talonneur", "2ème ligne": "2ème ligne",
                     "3ème ligne": "3ème ligne aile", "Charnière": "9", "Centre": "12-13", "Ailier/Arrière": "11-14"}
PROFIL_LIBELLE = {"Pilier": "Piliers", "Talonneur": "Talonneurs", "2ème ligne": "2ème ligne",
                  "3ème ligne aile": "3ème ligne aile (6-7)", "3ème ligne centre": "3ème ligne centre (8)", "9": "Demi de mêlée (9)", "10": "Ouvreur (10)",
                  "12-13": "Centres (12-13)", "11-14": "Ailiers (11-14)", "15": "Arrière (15)"}


def _ppid_fin(xml_name):
    """Poste précis du club (Pilier, Talon, 2L, 3LC, 3LA, 9, 10, 12-13, 11-14, 15) réglé dans
    « Joueurs et accès », même rapprochement de nom que _poste_effectif. None si non réglé."""
    if not hasattr(g, "_ppid_fins"):
        rows = get_db().execute(
            "SELECT first_name, last_name, ppid_position FROM players WHERE ppid_position IS NOT NULL AND ppid_position <> ''"
        ).fetchall()
        g._ppid_fins = [((r["first_name"] or "").strip(), (r["last_name"] or "").strip(), r["ppid_position"])
                        for r in rows if r["ppid_position"] in PPID_VERS_PROFIL]
    initiale = xml_name.split(".")[0].strip().casefold() if "." in xml_name else ""
    best, score = None, 0.0
    for prenom, nom, ppid in g._ppid_fins:
        if initiale and prenom and prenom[:1].casefold() != initiale:
            continue
        sc = max(_composition_name_score(nom, xml_name), _composition_name_score(f"{prenom} {nom}", xml_name))
        if sc > score:
            best, score = ppid, sc
    return best if score >= 0.8 else None


# Maillot de la composition (n°1 à 23) -> profil de notation. Le banc (16 à 23) n'a pas de poste fixe : poste habituel.
NUMERO_PROFIL = {1: "Pilier", 2: "Talonneur", 3: "Pilier", 4: "2ème ligne", 5: "2ème ligne", 6: "3ème ligne aile",
                 7: "3ème ligne aile", 8: "3ème ligne centre", 9: "9", 10: "10", 11: "11-14", 12: "12-13", 13: "12-13",
                 14: "11-14", 15: "15"}


def _profil_note(xml_name, poste_match, numero=None, poste_saisi=None, habituel=None):
    """(profil de notation, précis ?) d'un joueur sur un match. Le poste précis du club est utilisé
    s'il correspond au poste joué ce jour-là ; sinon (changement de poste, poste non réglé) profil
    par défaut du poste (9 pour les charnières, 11-14 pour ailiers/arrières). « précis » est False
    quand 9/10 ou 11-14/15 n'a pas pu être déterminé."""
    # Le numéro de maillot de la composition donne le poste précis (le 11 est un ailier, le 10 un
    # ouvreur...), sauf si le poste joué saisi à la main dit autre chose.
    num = NUMERO_PROFIL.get(numero)
    if num and (poste_saisi is None or bareme.PROFIL_FAMILLE[num] == poste_saisi):
        return num, True
    # Remplaçant : poste où il a le plus joué en titulaire cette saison (Lee, centre sur le papier,
    # joue surtout à l'aile), avant le poste réglé sur le site.
    if habituel and (poste_saisi is None or bareme.PROFIL_FAMILLE[habituel] == poste_saisi):
        return habituel, True
    fin = _ppid_fin(xml_name)
    profil = PPID_VERS_PROFIL.get(fin) if fin else None
    if profil and (poste_match is None or bareme.PROFIL_FAMILLE[profil] == poste_match):
        return profil, True
    if poste_match not in PROFIL_PAR_DEFAUT:
        return None, True
    defaut = PROFIL_PAR_DEFAUT[poste_match]
    return defaut, poste_match not in ("Charnière", "Ailier/Arrière", "3ème ligne")


def _bareme_courant():
    ov = {}
    for r in get_db().execute("SELECT poste, critere, poids, cible, plancher FROM bareme_reglages").fetchall():
        ov[(r["poste"], r["critere"])] = (r["poids"], r["cible"], r["plancher"])
    return bareme.bareme_effectif(ov)


def _notes_saison(selected, bar=None):
    if bar is not None:
        return _notes_saison_calc(selected, bar)
    _assurer_references(_bareme_courant())
    return _cached_result("notes", selected, lambda: _notes_saison_calc(selected),
                          extra=repr((sorted(bareme.NOTE_REF.items()), sorted(bareme.X_REF.items()))))


# Corrections ponctuelles de stats pour un joueur sur un match (20 oct. 2026) : (adversaire, joueur) -> ajouts.
# Trébuchaire / Bayonne : l'interception compte comme un franchissement (uniquement ce cas, pas une règle générale).
CORRECTIONS_MANUELLES = {("Aviron Bayonnais", "trebuchaire"): {"attack": {"break": 1}, "defense": {"ballons_recuperes": -1}}}


def _appliquer_corrections_manuelles(m, cle_joueur, rows):
    corr = CORRECTIONS_MANUELLES.get(((m.get("opponent") or "").strip(), cle_joueur))
    if not corr:
        return rows
    out = dict(rows)
    for table, ajouts in corr.items():
        ligne = dict(out.get(table) or {})
        for k, v in ajouts.items():
            ligne[k] = max(0, (ligne.get(k) or 0) + v)
        out[table] = ligne
    return out


_REFS_LOCK = threading.Lock()
_REFS_STATE = {"key": None, "en_cours": False}


def _assurer_references(bar):
    """Références par poste (note au poste et Facteur X) = moyennes réelles de TOUS les matchs en base,
    recalculées dès qu'un match est ajouté ou modifié ou que le barème change. Postes avec moins de
    REF_MIN_ECHANTILLON notes : valeur de départ (X) ou pas de recentrage (note)."""
    if _REFS_STATE["en_cours"]:
        return
    tous = _hors_amicaux(_season_context()[0])
    key = (tuple((m["id"], m.get("_sig")) for m in tous), _deps_signature(), repr(sorted((bar or {}).items())) if bar else "")
    if _REFS_STATE["key"] == key:
        return
    with _REFS_LOCK:
        if _REFS_STATE["key"] == key or _REFS_STATE["en_cours"]:
            return
        _REFS_STATE["en_cours"] = True
        try:
            notes_p, x_p = {}, {}
            for j in _notes_saison_calc(tous, bar or _bareme_courant()):
                for x in j["matchs"]:
                    r = x.get("res")
                    if not r or x["minutes"] < 50:
                        continue
                    notes_p.setdefault(x["poste"], []).append(r.get("note_brut", r["note"]))
                    if r.get("x") and r["x"].get("brut") is not None:
                        x_p.setdefault(x["poste"], []).append(r["x"]["brut"])
            n_ref = {p: round(sum(v) / len(v), 2) for p, v in notes_p.items() if len(v) >= bareme.REF_MIN_ECHANTILLON}
            # Profil avec trop peu de notes (ex. un seul n°8 dans l'effectif) : référence de sa famille de poste
            # (3ème ligne aile + centre réunies), pour ne pas recentrer un joueur sur lui-même.
            for p in bareme.POSTES:
                if p in n_ref:
                    continue
                fam = bareme.PROFIL_FAMILLE.get(p)
                pool = [v for q, lst in notes_p.items() if bareme.PROFIL_FAMILLE.get(q) == fam for v in lst]
                if len(pool) >= bareme.REF_MIN_ECHANTILLON:
                    n_ref[p] = round(sum(pool) / len(pool), 2)
            _REFS_STATE["echantillons"] = {p: len(v) for p, v in notes_p.items()}
            x_ref = dict(bareme.X_REF_DEFAUT)
            x_ref.update({p: round(sum(v) / len(v), 2) for p, v in x_p.items() if len(v) >= bareme.REF_MIN_ECHANTILLON})
            bareme.NOTE_REF = n_ref
            bareme.X_REF = x_ref
            _REFS_STATE["key"] = key
        finally:
            _REFS_STATE["en_cours"] = False


def _notes_saison_calc(selected, bar=None):
    bar = bar or _bareme_courant()
    _assurer_references(bar)
    joueurs = {}
    infos_matchs = {m["id"]: _match_infos_full(m) for m in selected}
    minutes_profil = {}
    for infos in infos_matchs.values():
        for c, info in infos.items():
            p = NUMERO_PROFIL.get(info.get("numero"))
            if p and info["minutes"] and (info["poste"] is None or bareme.PROFIL_FAMILLE[p] == info["poste"]):
                minutes_profil.setdefault(c, {})
                minutes_profil[c][p] = minutes_profil[c].get(p, 0) + info["minutes"]
    habituels = {c: max(d, key=d.get) for c, d in minutes_profil.items()}
    for m in selected:
        ins = m["instances"]
        attack = compute_player_attack_table(ins)
        defense = compute_player_defense_table(ins)
        ruck = compute_player_ruck_table(ins)
        tabs = {"attack": attack, "defense": defense, "ruck": ruck}
        by = {k: {r["name"].strip().casefold(): r for r in t["rows"]} for k, t in tabs.items()}
        infos = infos_matchs[m["id"]]
        noms = {r["name"] for t in tabs.values() for r in t["rows"]}
        for nom in noms:
            c = nom.strip().casefold()
            info = infos.get(c)
            if not info or not info["minutes"]:
                continue
            poste, precis = _profil_note(nom, info["poste"] or _poste_effectif(nom), info.get("numero"), info["poste"], habituels.get(c))
            if not poste:
                continue
            rows = {k: by[k].get(c) for k in by}
            rows = _appliquer_corrections_manuelles(m, c, rows)
            rows = _injecter_chasses(m, c, rows)
            res = bareme.note_match(poste, rows, info["minutes"], info["yellow"], info["red"], bar)
            if res and any(d["critere"] == "kicks_pct" for d in res["detail"]):
                # Note du même match sans la réussite au but : sert à la faire compter TOUJOURS sur la saison.
                bar_sb = {**bar, poste: {**bar[poste], "kicks_pct": (0,) + tuple(bar[poste]["kicks_pct"][1:])}}
                r_sb = bareme.note_match(poste, rows, info["minutes"], info["yellow"], info["red"], bar_sb)
                res["note_sans_but"] = r_sb["note"] if r_sb else res["note"]
            j = joueurs.setdefault(c, {"name": nom, "matchs": [], "approx": False})
            j["approx"] = j["approx"] or not precis
            j["matchs"].append({"id": m["id"], "opponent": m.get("opponent") or "?", "date": m.get("match_date"),
                                "minutes": info["minutes"], "poste": poste, "res": res, "rows": rows,
                                "yellow": info["yellow"], "red": info["red"],
                                "raison": None if res else ("moins de %d min" % bareme.MIN_MINUTES if info["minutes"] < bareme.MIN_MINUTES else "pas de stats codées")})
    out = []
    for j in joueurs.values():
        notes = [x for x in j["matchs"] if x["res"]]
        # Remplaçant : les courts passages (< 30 min) sont cumulés et notés ensemble sur la saison.
        courts = [x for x in j["matchs"] if not x["res"] and 0 < x["minutes"] < bareme.MIN_MINUTES
                  and any(x["rows"].values())]
        if courts and sum(x["minutes"] for x in courts) >= bareme.MIN_MINUTES:
            mins_c = sum(x["minutes"] for x in courts)
            par = {}
            for x in courts:
                par[x["poste"]] = par.get(x["poste"], 0) + x["minutes"]
            poste_c = max(par, key=par.get)
            fam = {k: _fusion_lignes([x["rows"].get(k) for x in courts]) for k in ("attack", "defense", "ruck")}
            res_c = bareme.note_match(poste_c, fam, mins_c, sum(x["yellow"] for x in courts),
                                      sum(x["red"] for x in courts), bar)
            if res_c:
                notes.append({"minutes": mins_c, "poste": poste_c, "res": res_c})
                for x in courts:
                    x["raison"] = "courte entrée, cumulée dans la note de saison"
                    x["cumul"] = True
                j["cumul_min"] = mins_c
        if not notes:
            out.append({**j, "note": None, "minutes": sum(x["minutes"] for x in j["matchs"]),
                        "poste": (j["matchs"][0]["poste"] if j["matchs"] else None), "criteres": [], "malus": 0,
                        "x_note": None, "x_atouts": []})
            continue
        mins = sum(x["minutes"] for x in notes)
        # Note de saison « objective » : à partir de NB_MATCHS_ECART matchs notés, on écarte la meilleure et la
        # moins bonne performance. Elles restent visibles dans le suivi (match par match, évolution).
        ecartes = []
        notes_tous = notes
        if len(notes) >= bareme.NB_MATCHS_ECART:
            tri = sorted(range(len(notes)), key=lambda i: (notes[i]["res"]["note"], i))
            ecartes = [notes[tri[0]], notes[tri[-1]]]
            notes = [x for i, x in enumerate(notes) if i not in (tri[0], tri[-1])]
        mins_note = sum(x["minutes"] for x in notes)

        def _pts_essais(x):
            return sum(b["points"] for b in (x["res"].get("bonus") or []) if b["label"] == "Essais")
        # Les essais comptent TOUJOURS (jamais écartés) : la note retenue est calculée sans le bonus d'essais,
        # puis on ajoute le bonus d'essais moyen de TOUS les matchs.
        mins_tous = sum(x["minutes"] for x in notes_tous)
        # Même principe pour la réussite au but des buteurs : sa part dans la note de chaque match (note avec
        # moins note sans) est moyennée sur TOUS les matchs où elle est notée, jamais écartée.
        def _sb(x):
            return x["res"].get("note_sans_but", x["res"]["note"])
        bute = [x for x in notes_tous if "note_sans_but" in x["res"]]
        part_but = (sum((x["res"]["note"] - x["res"]["note_sans_but"]) * x["minutes"] for x in bute)
                    / sum(x["minutes"] for x in bute)) if bute else 0.0
        note = (sum((_sb(x) - _pts_essais(x)) * x["minutes"] for x in notes) / mins_note
                + sum(_pts_essais(x) * x["minutes"] for x in notes_tous) / mins_tous + part_but)
        note = max(0.0, min(10.0, note))
        par_poste = {}
        for x in notes:
            par_poste[x["poste"]] = par_poste.get(x["poste"], 0) + x["minutes"]
        poste_princ = max(par_poste, key=par_poste.get)
        crit = {}
        for x in notes:
            for d in x["res"]["detail"]:
                c = crit.setdefault(d["critere"], {"label": d["label"], "w": 0.0, "s": 0.0, "v": 0.0, "poids": d["poids"]})
                c["w"] += x["minutes"]
                c["s"] += d["score"] * x["minutes"]
                c["v"] += d["valeur"] * x["minutes"]
        criteres = sorted([{"label": v["label"], "score": round(v["s"] / v["w"], 1), "poids": v["poids"],
                            "valeur": round(v["v"] / v["w"], 1)}
                           for v in crit.values()], key=lambda d: -d["poids"])
        malus = round(-sum(sum(mm["points"] for mm in x["res"]["malus"]) for x in notes) / len(notes), 1)
        notes_crit = {d["critere"] for x in notes for d in x["res"]["detail"]}
        manq = {}
        for x in notes:
            for mq in x["res"].get("manquants") or []:
                if mq["critere"] not in notes_crit:
                    e = manq.setdefault(mq["critere"], {"label": mq["label"], "poids": mq["poids"], "n": 0})
                    e["n"] += mq["n"]
        manquants = sorted(manq.values(), key=lambda e: -e["poids"])
        ajust = {}
        for x in notes:
            for kind, lst in (("bonus", x["res"].get("bonus") or []), ("malus", x["res"].get("malus") or [])):
                for it in lst:
                    e = ajust.setdefault((kind, it["label"]), {"kind": kind, "label": it["label"], "points": 0.0, "n": 0})
                    e["points"] += it["points"]
                    e["n"] += it.get("n") or 0
        ess = [x for x in notes_tous if _pts_essais(x)]
        if ess:
            ajust[("bonus", "Essais")] = {"kind": "bonus", "label": "Essais", "points": sum(_pts_essais(x) for x in ess),
                                          "n": sum(next((b.get("n") or 0 for b in x["res"]["bonus"] if b["label"] == "Essais"), 0) for x in ess)}
        ajustements = sorted(({**e, "points": round(e["points"], 1)} for e in ajust.values()),
                             key=lambda e: (e["kind"] != "bonus", -abs(e["points"])))
        # Facteur X : note moyenne (pondérée par les minutes) et atouts hors poste.
        xs = [x for x in notes if x["res"].get("x")]
        x_note, x_atouts = None, []
        # Pas de Facteur X sans assez de temps de jeu : 20 min sur un match, 60 min sur la saison.
        seuil_x = bareme.X_MIN_MATCH if len(selected) == 1 else bareme.X_MIN_SAISON
        if xs and sum(x["minutes"] for x in xs) >= seuil_x:
            xm = sum(x["minutes"] for x in xs)
            x_note = round(sum(x["res"]["x"]["note"] * x["minutes"] for x in xs) / xm, 1)
            agr = {}
            for x in xs:
                for t in x["res"]["x"]["atouts"]:
                    e = agr.setdefault(t["critere"], {"label": t["label"], "type": t["type"], "cible": t["cible"], "w": 0.0, "s": 0.0, "v": 0.0})
                    e["w"] += x["minutes"]; e["s"] += t["score"] * x["minutes"]; e["v"] += t["valeur"] * x["minutes"]
            # Les essais comptent toujours : leur critère est calculé sur tous les matchs, pas seulement les retenus.
            xs_tous = [x for x in notes_tous if x["res"].get("x")]
            ess_t = [(t, x["minutes"]) for x in xs_tous for t in x["res"]["x"]["atouts"] if t["critere"] == "essai"]
            if ess_t and "essai" in agr:
                w_t = sum(mn for _t, mn in ess_t)
                s_all = sum(t["score"] * mn for t, mn in ess_t) / w_t
                s_ret = agr["essai"]["s"] / agr["essai"]["w"]
                poids_tot = sum(max(1, next((t.get("poids", 1) for x in xs for t in x["res"]["x"]["atouts"] if t["critere"] == k), 1))
                                for k in agr) or 1
                poids_e = next((t.get("poids", 1) for t, _mn in ess_t), 1)
                x_note = round(max(0.0, min(10.0, x_note + poids_e / poids_tot * (s_all - s_ret))), 1)
                agr["essai"]["s"] = s_all * agr["essai"]["w"]
                agr["essai"]["v"] = sum(t["valeur"] * mn for t, mn in ess_t) / w_t * agr["essai"]["w"]
            x_atouts = sorted(({"label": e["label"], "type": e["type"], "cible": e["cible"], "score": round(e["s"] / e["w"], 1),
                                "valeur": round(e["v"] / e["w"], 1)} for e in agr.values()), key=lambda e: -e["score"])
        forts = [c for c in sorted(criteres, key=lambda d: -d["score"]) if c["score"] >= 6][:2]
        faibles = [c for c in sorted(criteres, key=lambda d: d["score"]) if c["score"] < 5][:2]
        out.append({**j, "note": round(note, 1), "minutes": mins, "poste": poste_princ, "criteres": criteres,
                    "malus": malus, "postes": par_poste, "forts": forts, "faibles": faibles,
                    "ajustements": ajustements, "manquants": manquants, "x_note": x_note, "x_atouts": x_atouts,
                    "ecartes": [{"opponent": x.get("opponent"), "note": round(x["res"]["note"], 1)} for x in ecartes]})
    ordre = {p: i for i, p in enumerate(bareme.POSTES)}
    out.sort(key=lambda j: (ordre.get(j["poste"], 99), -(j["note"] if j["note"] is not None else -1), j["name"].casefold()))
    return out


def _note_evolution(j):
    """Note de chaque match du joueur, dans l'ordre des dates (pour le petit graphique)."""
    pts = [x for x in j.get("matchs") or [] if x.get("res") and x["res"].get("note") is not None]
    pts.sort(key=lambda x: (x.get("date") or "9999", x.get("id") or 0))
    return [{"label": x["opponent"], "note": round(x["res"]["note"], 1), "minutes": x["minutes"],
             "x": (x["res"].get("x") or {}).get("note") if isinstance(x["res"].get("x"), dict) else None} for x in pts]


def _notes_joueurs_avec_ecart(joueurs):
    moy_poste = {}
    for p in bareme.POSTES:
        notes = [(j["note"], j["minutes"]) for j in joueurs if j["poste"] == p and j["note"] is not None]
        tm = sum(m for _n, m in notes)
        moy_poste[p] = round(sum(n * m for n, m in notes) / tm, 1) if tm else None
    for j in joueurs:
        moy = moy_poste.get(j["poste"])
        j["ecart"] = round(j["note"] - moy, 1) if (moy is not None and j["note"] is not None) else None
        j["moyenne_poste"] = moy
        j["evo"] = _note_evolution(j)
        j["key"] = j["name"].strip().casefold()
    return joueurs


def _radar_joueur(j, tous_joueurs, bar):
    """Radar d'un joueur sur les attentes de son poste (barème du club), face à la moyenne des joueurs du même
    poste. Les rows viennent du calcul des notes : mêmes critères, mêmes cibles. None si < 40 min au poste."""
    import math
    poste = j["poste"]
    if poste not in bar or poste not in bareme.PROFILS:
        return None

    def donnees(jj):
        ms = [x for x in jj["matchs"] if x["poste"] == poste and x["minutes"] > 0]
        minutes = sum(x["minutes"] for x in ms)
        rows = {k: _fusion_lignes([x["rows"].get(k) for x in ms]) for k in ("attack", "defense", "ruck")}
        return rows, minutes, len(ms)

    rows_j, min_j, nb_j = donnees(j)
    if min_j < 40:
        return {"manque": True, "minutes": min_j}
    reglages = {c: r for c, r in bar[poste].items() if r[0] > 0 and c in bareme.CRITERES}
    attentes = [(nom, {c: p for c, p in crits.items() if c in reglages}) for nom, crits in bareme.PROFILS[poste]]
    attentes = [(nom, crits) for nom, crits in attentes if crits]
    pool = [(jj, donnees(jj)) for jj in tous_joueurs if jj["poste"] == poste]
    pool = [(jj, d) for jj, d in pool if d[1] >= 40]

    def evaluer(rows, mn):
        ev = {c: bareme.evaluer_critere(c, r[1], r[2], rows, mn) for c, r in reglages.items()}
        pen = _v(rows.get("attack"), "penalite_off", "penalite_def", "penalite_autre") * 80 / mn
        return ev, pen

    ev_j = evaluer(rows_j, min_j)
    ev_pool = [evaluer(d[0], d[1]) for _jj, d in pool]

    def score_att(ev, crits):
        tot = sum(p for c, p in crits.items() if ev[c]["score"] is not None)
        return round(10 * sum(p * ev[c]["score"] for c, p in crits.items() if ev[c]["score"] is not None) / tot) if tot else None

    def moy(vals):
        v = [x for x in vals if x is not None]
        return sum(v) / len(v) if v else None

    axes = []
    for nom_att, crits in attentes:
        axes.append({"label": nom_att, "score": score_att(ev_j[0], crits), "moy": moy([score_att(e[0], crits) for e in ev_pool])})

    def sc_disc(pen):
        return round(max(0, min(100, 100 * (1 - pen / 3))))
    axes.append({"label": "Discipline", "score": sc_disc(ev_j[1]), "moy": moy([sc_disc(e[1]) for e in ev_pool])})
    criteres = []
    for nom_att, crits in attentes:
        for c in sorted(crits, key=lambda c: -crits[c]):
            r = reglages[c]
            criteres.append({"attente": nom_att, "label": bareme.CRITERES[c][0], "type": bareme.CRITERES[c][1],
                             "valeur": ev_j[0][c]["valeur"], "score": ev_j[0][c]["score"], "cible": r[1], "poids": r[0],
                             "moy": moy([e[0][c]["valeur"] for e in ev_pool])})
    n = len(axes)
    cx, cy, R = 300, 275, 215

    def pt(i, frac):
        ang = -math.pi / 2 + 2 * math.pi * i / n
        return round(cx + R * frac * math.cos(ang), 1), round(cy + R * frac * math.sin(ang), 1)
    for i, ax in enumerate(axes):
        ax["axis_end"] = pt(i, 1)
        lx, ly = pt(i, 1.12)
        ax["label_pos"] = (lx, ly)
        parts = ax["label"].split(" / ")
        ax["label_lines"] = [" / ".join(parts[:(len(parts) + 1) // 2]) + (" /" if len(parts) > 1 else "")] + \
                            ([" / ".join(parts[(len(parts) + 1) // 2:])] if len(parts) > 1 else [])
        ax["anchor"] = "middle" if abs(lx - cx) < 20 else ("start" if lx > cx else "end")
        ax["point"] = pt(i, (ax["score"] or 0) / 100)
    poly = " ".join(f"{x},{y}" for x, y in (pt(i, (ax["score"] or 0) / 100) for i, ax in enumerate(axes)))
    poly_moy = " ".join(f"{x},{y}" for x, y in (pt(i, (ax["moy"] or 0) / 100) for i, ax in enumerate(axes)))
    rings = [" ".join(f"{x},{y}" for x, y in (pt(i, f) for i in range(n))) for f in (0.25, 0.5, 0.75, 1)]
    return {"axes": axes, "criteres": criteres, "poly": poly, "poly_moy": poly_moy, "rings": rings, "cx": cx, "cy": cy,
            "minutes": min_j, "matchs": nb_j, "pool": len(pool)}


def _s(n, un, plusieurs=None):
    """« 1 essai », « 2 essais » : accord simple."""
    return f"{n} {un if n < 2 else (plusieurs or un + 's')}"


def _temps_forts(x):
    """Actions marquantes d'un joueur sur un match (positives et négatives), d'après les lignes du match."""
    r = x["rows"]
    att, dfn, ruk = r.get("attack"), r.get("defense"), r.get("ruck")
    pos, neg = [], []
    for n, un, pl in ((_v(ruk, "essai"), "essai", None), (_v(att, "break"), "franchissement", None),
                      (_v(att, "def_battu"), "défenseur battu", None), (_v(att, "offload_plus"), "offload réussi", None),
                      (_v(dfn, "interception"), "interception", None),
                      (max(0, _v(dfn, "ballons_recuperes") - _v(dfn, "interception")), "ballon récupéré", None),
                      (_v(dfn, "plaquage_dominant"), "plaquage dominant", None)):
        if n:
            pos.append(_s(n, un, pl))
    for n, un in ((_v(att, "pdb"), "ballon perdu"), (_v(att, "penalite_off", "penalite_def", "penalite_autre"), "pénalité"),
                  (_v(att, "passe_minus"), "passe ratée"), (_v(dfn, "plaquage_rate"), "plaquage raté")):
        if n:
            neg.append(_s(n, un))
    if x.get("yellow"):
        neg.append(_s(x["yellow"], "carton jaune", "cartons jaunes"))
    if x.get("red"):
        neg.append(_s(x["red"], "carton rouge", "cartons rouges"))
    return {"pos": pos, "neg": neg}


def _tendance(evo):
    """Tendance de forme d'après les notes de match, dans l'ordre des dates."""
    notes = [e["note"] for e in evo if e.get("note") is not None]
    if len(notes) < 3:
        return None
    recent = notes[-2:]
    avant = notes[:-2]
    m_r, m_a = sum(recent) / len(recent), sum(avant) / len(avant)
    ecart = m_r - m_a
    if ecart >= 0.8:
        etat, fleche = "en progression", "▲"
    elif ecart <= -0.8:
        etat, fleche = "en baisse", "▼"
    else:
        etat, fleche = "stable", "▶"
    return {"etat": etat, "fleche": fleche, "recent": round(m_r, 1), "avant": round(m_a, 1), "ecart": round(ecart, 1),
            "nb": len(notes)}


def _fiabilite(j, joues):
    """Fiabilité de la note de saison : temps de jeu, nombre de matchs notés, part des critères réellement évalués."""
    notes = [x for x in joues if x.get("res")]
    mins = sum(x["minutes"] for x in notes)
    if not notes or mins <= 0:
        return None
    couv = sum((x["res"].get("couverture", 100)) * x["minutes"] for x in notes) / mins
    pts = (2 if mins >= 240 else 1 if mins >= 120 else 0) + (2 if len(notes) >= 4 else 1 if len(notes) >= 2 else 0) \
        + (2 if couv >= 90 else 1 if couv >= 75 else 0)
    niveau, cls = ("Solide", "ok") if pts >= 5 else (("Correcte", "mid") if pts >= 3 else ("Fragile", "low"))
    raisons = [f"{mins} min notées sur {len(notes)} match{'s' if len(notes) > 1 else ''}", f"{round(couv)} % des critères du poste évalués"]
    if mins < 120:
        raisons.append("peu de temps de jeu : la note bouge vite")
    return {"niveau": niveau, "cls": cls, "points": pts, "raisons": raisons}


def _conquete_pied(joues):
    """Totaux saison d'un joueur : lancers, prises de balle, TQB et réussite au but (transfos + pénalités + drops)."""
    r = _fusion_lignes([x["rows"].get("ruck") for x in joues]) or {}
    out = []
    for lab, ok, ko in (("Lancé", "lancer_gagne", "lancer_perdu"), ("Sauteur", "sauteur_plus", "sauteur_moins"),
                        ("TQB", "tqb_plus", "tqb_moins")):
        n_ok, n_ko = _v(r, ok), _v(r, ko)
        if n_ok + n_ko:
            out.append({"label": lab, "ok": n_ok, "tot": n_ok + n_ko, "pct": round(100 * n_ok / (n_ok + n_ko)), "detail": None})
    det = [(lab, _v(r, ok), _v(r, te)) for lab, ok, te in (("transfos", "transfo_reussies", "transfo_tentees"),
                                                           ("pénalités", "penalite_reussies", "penalite_tentees"),
                                                           ("drops", "drop_reussis", "drop_tentes"))]
    tent = sum(d[2] for d in det)
    if tent:
        reus = sum(d[1] for d in det)
        out.append({"label": "Réussite au but", "ok": reus, "tot": tent, "pct": round(100 * reus / tent),
                    "detail": " · ".join(f"{d[1]}/{d[2]} {d[0]}" for d in det if d[2])})
    return out


# Bandeau « Spécialité » de la fiche récap : 3-4 chiffres clés selon le poste du joueur (toutes ses stats restent
# affichées dessous). Chaque entrée : (libellé, type, clés). Les lancers en touche et la réussite au but s'ajoutent
# à part (_conquete_pied), pour tout joueur qui en a, quel que soit son poste.
_SPE_POSTE = {
    "Pilier": [("Plaquages réussis", "pct", "defense", "plaquage_reussis", "plaquage_tentes"),
               ("Contacts +", "pctk", "attaque", "contact_pct", "contact_plus"),
               ("Mêlées off. gagnées", "num", "conquete", "melee_off_gagnee"),
               ("Contre-rucks gagnés", "num", "defense2", "contre_ruck")],
    "Talonneur": [("Plaquages réussis", "pct", "defense", "plaquage_reussis", "plaquage_tentes"),
                  ("Contacts +", "pctk", "attaque", "contact_pct", "contact_plus"),
                  ("Mêlées off. gagnées", "num", "conquete", "melee_off_gagnee")],
    "2ème ligne": [("Sauteur +", "pct2", "conquete", "sauteur_plus", "sauteur_moins"),
                   ("TQB +", "pct2", "conquete", "tqb_plus", "tqb_moins"),
                   ("Plaquages réussis", "pct", "defense", "plaquage_reussis", "plaquage_tentes"),
                   ("Contre-rucks gagnés", "num", "defense2", "contre_ruck")],
    "3ème ligne aile": [("Plaquages réussis", "pct", "defense", "plaquage_reussis", "plaquage_tentes"),
                        ("Contacts +", "pctk", "attaque", "contact_pct", "contact_plus"),
                        ("Ballons récupérés", "num", "defense", "ballons_recuperes"),
                        ("Défenseurs battus", "num", "attaque", "def_battu")],
    "3ème ligne centre": [("Plaquages réussis", "pct", "defense", "plaquage_reussis", "plaquage_tentes"),
                          ("Contacts +", "pctk", "attaque", "contact_pct", "contact_plus"),
                          ("Ballons récupérés", "num", "defense", "ballons_recuperes"),
                          ("Défenseurs battus", "num", "attaque", "def_battu")],
    "9": [("Passes propres", "pctk", "attaque", "passe_pct", "passe_plus"),
          ("Jeu au pied +", "num", "jeu_au_pied", "jap_plus"),
          ("Plaquages réussis", "pct", "defense", "plaquage_reussis", "plaquage_tentes")],
    "10": [("Passes propres", "pctk", "attaque", "passe_pct", "passe_plus"),
           ("Jeu au pied +", "num", "jeu_au_pied", "jap_plus"),
           ("Plaquages réussis", "pct", "defense", "plaquage_reussis", "plaquage_tentes"),
           ("Défenseurs battus", "num", "attaque", "def_battu")],
    "12-13": [("Contacts +", "pctk", "attaque", "contact_pct", "contact_plus"),
              ("Défenseurs battus", "num", "attaque", "def_battu"),
              ("Plaquages réussis", "pct", "defense", "plaquage_reussis", "plaquage_tentes"),
              ("Passes propres", "pctk", "attaque", "passe_pct", "passe_plus")],
    "11-14": [("Défenseurs battus", "num", "attaque", "def_battu"),
              ("Breaks", "num", "attaque", "break"),
              ("Essais", "num", "jeu_au_pied", "essai"),
              ("Réceptions +", "num", "jeu_au_pied", "rce_plus")],
    "15": [("Défenseurs battus", "num", "attaque", "def_battu"),
           ("Breaks", "num", "attaque", "break"),
           ("Jeu au pied +", "num", "jeu_au_pied", "jap_plus"),
           ("Réceptions +", "num", "jeu_au_pied", "rce_plus")],
}


def _specialite(j, stats, conquete):
    """Cartes du bandeau Spécialité : chiffres clés du poste + lancers / réussite au but si le joueur en a."""
    bd = {b["key"]: b.get("total") or {} for b in (stats or [])}

    def val(blk, key):
        v = (bd.get(blk) or {}).get(key)
        return float(v) if isinstance(v, (int, float)) else (float(v) if v not in (None, "") and str(v).replace(".", "", 1).isdigit() else None)

    cartes = []
    for spec in _SPE_POSTE.get(j.get("poste") or "", []):
        lab, kind, blk = spec[0], spec[1], spec[2]
        if kind == "num":
            v = val(blk, spec[3])
            cartes.append({"label": lab, "value": f"{int(v)}" if v is not None else "0", "sub": "", "pct": None})
        elif kind == "pct":
            ok, tent = val(blk, spec[3]) or 0, val(blk, spec[4]) or 0
            if tent:
                cartes.append({"label": lab, "value": f"{round(100 * ok / tent)}%", "sub": f"{int(ok)} / {int(tent)}", "pct": round(100 * ok / tent)})
        elif kind == "pct2":
            ok, ko = val(blk, spec[3]) or 0, val(blk, spec[4]) or 0
            if ok + ko:
                cartes.append({"label": lab, "value": f"{round(100 * ok / (ok + ko))}%", "sub": f"{int(ok)} / {int(ok + ko)}", "pct": round(100 * ok / (ok + ko))})
        elif kind == "pctk":
            p = val(blk, spec[3])
            if p is not None:
                cartes.append({"label": lab, "value": f"{int(p)}%", "sub": "", "pct": int(p)})
    for c in (conquete or []):
        if c["label"] in ("Lancé", "Réussite au but"):
            lab = "Lancers en touche" if c["label"] == "Lancé" else "Réussite au but"
            sub = f"{c['ok']} / {c['tot']}" + (f" · {c['detail']}" if c.get("detail") else "")
            cartes.insert(0, {"label": lab, "value": f"{c['pct']}%", "sub": sub, "pct": c["pct"]})
    return cartes


def _points_cartons(joues):
    """Points marqués (essai 5, transfo 2, pénalité 3, drop 3) et cartons sur la saison."""
    r = _fusion_lignes([x["rows"].get("ruck") for x in joues]) or {}
    essais = _v(r, "essai")
    pts = 5 * essais + 2 * _v(r, "transfo_reussies") + 3 * _v(r, "penalite_reussies") + 3 * _v(r, "drop_reussis")
    return {"points": pts, "essais": essais, "jaunes": sum(x.get("yellow") or 0 for x in joues),
            "rouges": sum(x.get("red") or 0 for x in joues)}


def _retenu_radar(radar):
    """Points forts / faibles lus sur les attentes du poste (axes du radar), avec les critères qui les expliquent."""
    if not radar or not radar.get("axes"):
        return [], []
    crits = radar.get("criteres") or []

    def detail(att, fort):
        cs = [c for c in crits if c["attente"] == att and c["score"] is not None]
        cs.sort(key=lambda c: -c["score"] if fort else c["score"])
        return [{"label": c["label"], "score": round(c["score"], 1)} for c in cs[:2] if (c["score"] >= 6 if fort else c["score"] < 5)]
    ax = [x for x in radar["axes"] if x["score"] is not None]
    forts = [{"label": x["label"], "score": round(x["score"] / 10, 1), "crits": detail(x["label"], True)}
             for x in sorted((x for x in ax if x["label"] != "Discipline" and x["score"] >= 60), key=lambda x: -x["score"])[:2]]
    faibles = [{"label": x["label"], "score": round(x["score"] / 10, 1), "crits": detail(x["label"], False)}
               for x in sorted((x for x in ax if x["score"] < 50), key=lambda x: x["score"])[:2]]
    return forts, faibles


def _axes_travail(j, radar):
    """Les 2 critères du barème qui coûtent le plus de points : poids × (10 − note), note sous 6."""
    cands = []
    for c in (radar or {}).get("criteres") or []:
        if c["score"] is None or c["score"] >= 6:
            continue
        cands.append({"label": c["label"], "valeur": c["valeur"], "cible": c["cible"], "type": c["type"], "score": round(c["score"], 1),
                      "cout": c["poids"] * (10 - c["score"])})
    cands.sort(key=lambda c: -c["cout"])
    return cands[:2]


@app.route("/season/fiche")
def season_fiche():
    """Entrée « Fiche indiv » du menu Joueurs : choisir un joueur, puis page complète."""
    selected, ctx = _season_common("fiche")
    joueurs = _notes_saison(selected)
    groupes = []
    for p in bareme.POSTES:
        lst = [j for j in joueurs if j["poste"] == p]
        for j in lst:
            j["key"] = j["name"].strip().casefold()
        if lst:
            groupes.append({"poste": p, "joueurs": sorted(lst, key=lambda j: _joueur_nom_affiche(j["name"]))})
    return render_template("season_fiche.html", groupes=groupes, libelles=PROFIL_LIBELLE, display_name=_joueur_nom_affiche, **ctx)


# Bloc « Bilan » de la fiche d'un joueur (les autres blocs reprennent les colonnes de JOUEURS_SLIDES).
FICHE_BILAN = {"key": "bilan", "title": "BILAN", "table": "bilan", "groups": [
    {"label": "Volume", "cols": [{"key": "actions_codees", "label": "Actions codées", "kind": "num"}]},
    {"label": "Bilan global des actions", "cols": [
        {"key": "positives", "label": "Positives", "kind": "pos"},
        {"key": "neutres", "label": "Neutres", "kind": "num"},
        {"key": "negatives", "label": "Négatives", "kind": "neg"}]},
]}


def _fiche_stats(j, selected):
    """Toutes les stats d'UN joueur sur les matchs sélectionnés, pour sa fiche : un bloc par secteur
    (bilan, attaque, défense, conquête, jeu au pied & marque, discipline), une ligne par match où il a
    joué ou a des actions codées, puis le total. Ce sont les chiffres des pages Joueurs (match et saison),
    sans les autres joueurs. Les groupes de colonnes sans aucune action sur la période sont masqués."""
    cle = j["name"].strip().casefold()
    infos = {x.get("id"): x for x in (j.get("matchs") or [])}
    matchs = []          # [(méta du match, {"bilan" / "attack" / "defense" / "ruck": ligne ou None})]
    for m in selected:
        ins = m.get("instances")
        if not ins:
            continue
        attack = compute_player_attack_table(ins)
        defense = compute_player_defense_table(ins)
        ruck = compute_player_ruck_table(ins)
        bilan = compute_player_bilan_table(ins, attack_table=attack, defense_table=defense, ruck_table=ruck)
        lignes = {k: next((r for r in t["rows"] if r["name"].strip().casefold() == cle), None)
                  for k, t in (("bilan", bilan), ("attack", attack), ("defense", defense), ("ruck", ruck))}
        x = infos.get(m["id"]) or {}
        if not any(lignes.values()) and not x.get("minutes"):
            continue
        d = str(m.get("match_date") or "")
        matchs.append(({"id": m["id"], "opponent": m.get("opponent") or "?", "journee": m.get("journee"),
                        "date": f"{d[8:10]}/{d[5:7]}" if len(d) >= 10 else "",
                        "minutes": x.get("minutes") or None, "poste": x.get("poste") or "",
                        "amical": _est_amical(m)}, lignes))
    if not matchs:
        return []

    def valeurs(spec, lignes):
        src = _detail_derives(spec["table"], lignes.get(spec["table"]))
        if spec["table"] == "bilan":
            for k, v in _bilan_familles(lignes.get("attack"), lignes.get("defense")).items():
                src["fam_" + k] = v
        return {c["key"]: src.get(c["key"]) for g in spec["groups"] for c in g["cols"]}

    def vide(c, v):
        return not v or (c["kind"] == "fam" and not v[1])

    total_lignes = {k: _fusion_lignes([l.get(k) for _m, l in matchs]) for k in ("bilan", "attack", "defense", "ruck")}
    drapeaux = _grille_drapeaux(total_lignes)
    blocs = []
    for spec in [FICHE_BILAN] + JOUEURS_SLIDES + [RUCKS_SLIDE]:
        spec = _spec_selon_grille(spec, drapeaux)
        if spec is None:
            continue
        total = valeurs(spec, total_lignes)
        groupes = [{**g, "color": _SLIDE_GROUP_COLORS[i % 3]} for i, g in enumerate(spec["groups"])
                   if any(not vide(c, total.get(c["key"])) for c in g["cols"])]
        if not groupes:
            continue
        cols = [c for g in groupes for c in g["cols"]]
        rows = []
        for meta, lignes in matchs:
            v = valeurs(spec, lignes)
            rows.append({**meta, "v": {c["key"]: v.get(c["key"]) for c in cols},
                         "low": bool((lignes.get("defense") or {}).get("plaquage_low_sample"))})
        blocs.append({"key": spec["key"], "title": spec["title"], "groups": groupes, "cols": cols, "rows": rows,
                      "total": {c["key"]: total.get(c["key"]) for c in cols}})
    return blocs


@app.route("/season/joueur/<path:key>")
def season_joueur(key):
    """Page complète d'un joueur : note, Facteur X, minutes, matchs, radar sur son poste, critères et suivi."""
    selected, ctx = _season_common("fiche")
    joueurs = _notes_joueurs_avec_ecart(_notes_saison(selected))
    j = next((x for x in joueurs if x["key"] == key.strip().casefold()), None)
    if j is None:
        abort(404)
    radar = _radar_joueur(j, joueurs, _bareme_courant())
    joues = [x for x in j["matchs"] if x["minutes"] > 0]
    joues.sort(key=lambda x: (x.get("date") or "9999", x.get("id") or 0))
    for x in joues:
        x["tf"] = _temps_forts(x)
    stats_j = _fiche_stats(j, selected)
    conq_j = _conquete_pied(joues)
    spe_j = _specialite(j, stats_j, conq_j)
    if request.args.get("vue") == "recap":
        # Fiche récap : toutes les familles codées sur une seule page, prête à être exportée en PDF
        # et envoyée au joueur. Mêmes chiffres que « Toutes ses stats » (même fonction source).
        return render_template("season_joueur_recap.html", j=j, joues=joues, nb_matchs=len(joues),
                               stats=stats_j, libelles=PROFIL_LIBELLE, conquete=conq_j,
                               specialite=spe_j,
                               display_name=_joueur_nom_affiche, **ctx)
    return render_template("season_joueur.html", j=j, radar=radar, joues=joues, nb_matchs=len(joues),
                           stats=stats_j, specialite=spe_j,
                           tendance=_tendance(j["evo"]), axes=_axes_travail(j, radar), fiab=_fiabilite(j, joues), conquete=conq_j, pc=_points_cartons(joues),
                           ret_forts=_retenu_radar(radar)[0], ret_faibles=_retenu_radar(radar)[1],
                           libelles=PROFIL_LIBELLE, display_name=_joueur_nom_affiche,
                           min_minutes=bareme.MIN_MINUTES, **ctx)


@app.route("/season/notes")
def season_notes():
    selected, ctx = _season_common("notes")
    joueurs = _notes_saison(selected)
    groupes = []
    for p in bareme.POSTES:
        lst = [j for j in joueurs if j["poste"] == p]
        if lst:
            notes = [(j["note"], j["minutes"]) for j in lst if j["note"] is not None]
            tm = sum(m for _n, m in notes)
            moy = round(sum(n * m for n, m in notes) / tm, 1) if tm else None
            for j in lst:
                j["ecart"] = round(j["note"] - moy, 1) if (moy is not None and j["note"] is not None) else None
            groupes.append({"poste": p, "joueurs": lst, "moyenne": moy})
    for j in joueurs:
        j["evo"] = _note_evolution(j)
        j["key"] = j["name"].strip().casefold()
    approx = [_joueur_nom_affiche(j["name"]) for j in joueurs if j.get("approx")]
    return render_template("season_notes.html", groupes=groupes, approx=approx, libelles=PROFIL_LIBELLE, min_minutes=bareme.MIN_MINUTES,
                           malus=bareme.MALUS, display_name=_joueur_nom_affiche, **ctx)


# Conseils de saisie (Sportscode) pour les critères qu'on ne peut pas évaluer faute d'actions codées.
CONSEILS_DONNEES = {
    "jap_pct": "Qualifier chaque coup de pied de jeu courant avec +, = ou − (au moins 4 par match).",
    "kicks_pct": "Coder les tirs au but (transformations, pénalités, drops) avec leur résultat.",
    "offload_pct": "Qualifier les offloads (+, =, −).",
    "passes_pct": "Qualifier les passes (+, =, −) : au moins 8 passes codées.",
    "plaquage_pct": "Coder au moins 4 plaquages tentés avec leur résultat.",
    "plaquage_vp": "Coder au moins 4 plaquages tentés avec leur résultat.",
    "plaquage_dom": "Qualifier les plaquages (dominant / neutre / passif), au moins 4.",
    "contact_dom": "Qualifier les contacts (+, =, −), au moins 4 contacts codés.",
    "ruck_util": "Coder l'utilité au ruck (soutien utile / inutile).",
    "sauteur_pct": "Coder le résultat des touches (gagnée / perdue) sur le sauteur.",
    "lifteur_pct": "Coder le résultat des touches sur le lifteur.",
    "lancer_pct": "Coder les lancers en touche et leur résultat.",
    "melee_off_pct": "Coder les mêlées avec leur résultat.", "melee_def_pct": "Coder les mêlées avec leur résultat.",
    "rce_pct": "Qualifier les réceptions de coup d'envoi (+, =, −).",
    "aerien_pct": "Qualifier les duels aériens (+, =, −).",
}


@app.route("/season/notes/donnees")
def season_donnees():
    """Qualité des données : pour chaque match, les critères du barème qu'on n'a pas pu évaluer (pas assez
    d'actions codées), joueur par joueur, et ce qu'il faut qualifier dans Sportscode."""
    selected, ctx = _season_common("donnees")
    matchs, manques_total = [], {}
    for m in selected:
        lignes = []
        for j in _notes_saison([m]):
            x = j["matchs"][0] if j["matchs"] else None
            if not x or not x["minutes"]:
                continue
            res = x.get("res")
            if not res:
                if x["minutes"] >= bareme.MIN_MINUTES:
                    lignes.append({"name": j["name"], "poste": x["poste"], "minutes": x["minutes"], "note": None,
                                   "couverture": 0, "manquants": [], "raison": x.get("raison")})
                continue
            if not res.get("manquants") and res.get("couverture", 100) >= 100:
                continue
            for mq in res.get("manquants") or []:
                e = manques_total.setdefault(mq["critere"], {"label": mq["label"], "joueurs": 0, "poids": 0})
                e["joueurs"] += 1
                e["poids"] += mq["poids"]
            lignes.append({"name": j["name"], "poste": x["poste"], "minutes": x["minutes"], "note": res["note"],
                           "couverture": res.get("couverture", 100), "raison": None,
                           "manquants": [{**mq, "conseil": CONSEILS_DONNEES.get(mq["critere"])} for mq in res.get("manquants") or []]})
        lignes.sort(key=lambda l: (l["couverture"], l["name"].casefold()))
        matchs.append({"m": m, "lignes": lignes, "nb_joueurs": len(_notes_saison([m]))})
    resume = sorted(({"critere": k, **v, "conseil": CONSEILS_DONNEES.get(k)} for k, v in manques_total.items()),
                    key=lambda e: -e["poids"])
    return render_template("season_donnees.html", matchs=matchs, resume=resume, match_title=match_title, **ctx)


@app.route("/season/bareme", methods=["GET", "POST"])
def season_bareme():
    if request.method == "POST":
        if not session.get("is_admin"):
            flash("Connecte-toi pour modifier le barème.", "error")
            return redirect(url_for("login", next=request.path))
        db = get_db()
        for poste in bareme.POSTES:
            for crit in bareme.CRITERES:
                raw = [(request.form.get(f"{k}|{poste}|{crit}") or "").strip().replace(",", ".") for k in ("w", "c", "f")]
                if not any(raw):
                    continue
                try:
                    poids, cible, plancher = float(raw[0] or 0), float(raw[1] or 0), float(raw[2] or 0)
                except ValueError:
                    continue
                defaut = bareme.BAREME_DEFAUT.get(poste, {}).get(crit)
                if not defaut and poids <= 0:  # critère non retenu pour ce poste, laissé à 0
                    db.execute("DELETE FROM bareme_reglages WHERE poste = %s AND critere = %s", (poste, crit))
                    continue
                if defaut and (poids, cible, plancher) == tuple(float(x) for x in defaut):
                    db.execute("DELETE FROM bareme_reglages WHERE poste = %s AND critere = %s", (poste, crit))
                    continue
                db.execute("""INSERT INTO bareme_reglages (poste, critere, poids, cible, plancher) VALUES (%s,%s,%s,%s,%s)
                              ON CONFLICT (poste, critere) DO UPDATE SET poids = EXCLUDED.poids, cible = EXCLUDED.cible,
                              plancher = EXCLUDED.plancher""", (poste, crit, poids, cible, plancher))

            # Facteur X du poste : poids (si le poste a une liste dédiée), cible, plancher.
            for r in bareme.x_defaut(poste):
                crit = r["crit"]
                raw = [(request.form.get(f"{k}|{poste}|{crit}") or "").strip().replace(",", ".") for k in ("xw", "xc", "xf")]
                if not any(raw):
                    continue
                try:
                    poids = float(raw[0]) if raw[0] != "" else float(r["poids"] or 0)
                    cible, plancher = float(raw[1] or 0), float(raw[2] or 0)
                except ValueError:
                    continue
                if (poids, cible, plancher) == (float(r["poids"] or 0), float(r["cible"]), float(r["plancher"])):
                    db.execute("DELETE FROM bareme_reglages WHERE poste = %s AND critere = %s", (poste, "x:" + crit))
                    continue
                db.execute("""INSERT INTO bareme_reglages (poste, critere, poids, cible, plancher) VALUES (%s,%s,%s,%s,%s)
                              ON CONFLICT (poste, critere) DO UPDATE SET poids = EXCLUDED.poids, cible = EXCLUDED.cible,
                              plancher = EXCLUDED.plancher""", (poste, "x:" + crit, poids, cible, plancher))
        db.commit()
        flash("Barème enregistré.", "success")
        return redirect(url_for("season_bareme", m=request.form.getlist("m")))
    selected, ctx = _season_common("bareme")
    bar_full = _bareme_courant()
    bar = {p: {c: v for c, v in d.items() if c in bareme.CRITERES} for p, d in bar_full.items()}
    for p in bar:  # critères hors profil : proposés à poids 0 (cible / plancher d'un poste qui l'utilise)
        for c in bareme.CRITERES:
            if c not in bar[p]:
                ref = next((d[c] for d in bareme.BAREME_DEFAUT.values() if c in d), (0, 10, 0))
                bar[p][c] = (0, ref[1], ref[2])
    x_tables = {p: bareme.x_effectif(p, bar_full) for p in bareme.POSTES}
    _assurer_references(bar_full)
    refs = [{"poste": p, "note": bareme.NOTE_REF.get(p), "x": bareme.X_REF.get(p), "x_auto": p in bareme.X_REF and bareme.X_REF[p] != bareme.X_REF_DEFAUT.get(p)}
            for p in bareme.POSTES]
    return render_template("season_bareme.html", refs=refs, ref_min=bareme.REF_MIN_ECHANTILLON, bar=bar, x_tables=x_tables, postes=bareme.POSTES, criteres=bareme.CRITERES,
                           malus=bareme.MALUS, bonus=bareme.BONUS, min_minutes=bareme.MIN_MINUTES,
                           passes_charniere=bareme.PASSES_RATEES["9"][0], attentes=bareme.ATTENTE_DU_CRITERE, non_mesurables=bareme.NON_MESURABLES, libelles=PROFIL_LIBELLE, plaquage_rate=bareme.PLAQUAGE_RATE[0],
                           plaquage_rate_max=bareme.PLAQUAGE_RATE[1], calage=bareme.CALAGE, **ctx)


def _fmt_nb(v):
    v = float(v)
    return str(int(v)) if v == int(v) else str(round(v, 1)).replace(".", ",")


def _plans_formation(db):
    """Plans enregistrés {slug: {nom, data}} ; le plan « Ouvreur » existe toujours (contenu par défaut)."""
    plans = {}
    for r in db.execute("SELECT slug, nom, data FROM plans_formation ORDER BY nom").fetchall():
        try:
            plans[r["slug"]] = {"nom": r["nom"], "data": json.loads(r["data"])}
        except ValueError:
            continue
    # Les plans fournis d'office (Ouvreur, Talonneur, Demi de mêlée) existent toujours, dans cet ordre,
    # avant les plans créés par Téo ; un plan modifié et enregistré remplace son contenu d'origine.
    ordre = {}
    for slug, d in formation.DEFAUTS.items():
        ordre[slug] = plans.get(slug) or {"nom": d["nom"], "data": formation.plan_defaut(slug)}
    for slug, p in plans.items():
        ordre.setdefault(slug, p)
    return ordre


@app.route("/season/formation")
def season_formation():
    """Plan de formation au poste : objectifs, semaine type, routines, fiche d'évaluation.
    Indépendant des matchs sélectionnés ; modifiable (admin) directement dans la page."""
    selected, ctx = _season_common("formation")
    plans = _plans_formation(get_db())
    slug = request.args.get("p") or formation.SLUG_DEFAUT
    if slug not in plans:
        slug = formation.SLUG_DEFAUT
    return render_template("season_formation.html", modeles=formation.MODELES, plans=plans, slug=slug, slugs_defaut=list(formation.DEFAUTS), plan=plans[slug]["data"],
                           peut_modifier=bool(session.get("is_admin")), **ctx)


@app.route("/season/formation/<slug>/enregistrer", methods=["POST"])
@admin_required
def season_formation_save(slug):
    data = request.get_json(silent=True)
    if not formation.valider(data):
        return jsonify({"ok": False, "erreur": "Contenu invalide."}), 400
    brut = json.dumps(data, ensure_ascii=False)
    if len(brut) > 400_000:
        return jsonify({"ok": False, "erreur": "Plan trop volumineux."}), 400
    db = get_db()
    nom = (_plans_formation(db).get(slug) or {}).get("nom") or slug
    db.execute("""INSERT INTO plans_formation (slug, nom, data, updated_at) VALUES (%s,%s,%s,NOW())
                  ON CONFLICT (slug) DO UPDATE SET data = EXCLUDED.data, updated_at = NOW()""", (slug, nom, brut))
    db.commit()
    return jsonify({"ok": True})


@app.route("/season/formation/<slug>/reinitialiser", methods=["POST"])
@admin_required
def season_formation_reset(slug):
    """Remet le contenu d'origine d'un plan fourni d'office ; un plan créé en plus est supprimé."""
    db = get_db()
    if slug in formation.DEFAUTS:
        db.execute("DELETE FROM plans_formation WHERE slug = %s", (slug,))
        flash("Plan remis à son contenu d'origine.", "success")
    else:
        db.execute("DELETE FROM plans_formation WHERE slug = %s", (slug,))
        flash("Plan supprimé.", "success")
        slug = formation.SLUG_DEFAUT
    db.commit()
    return redirect(url_for("season_formation", p=slug))


@app.route("/season/formation/nouveau", methods=["POST"])
@admin_required
def season_formation_new():
    """Nouveau plan (autre poste) : copie du plan affiché, à adapter ensuite."""
    nom = (request.form.get("nom") or "").strip()[:60]
    if not nom:
        flash("Indique le poste du nouveau plan.", "error")
        return redirect(url_for("season_formation"))
    slug = re.sub(r"[^a-z0-9]+", "-", unicodedata.normalize("NFKD", nom).encode("ascii", "ignore").decode().lower()).strip("-") or "plan"
    db = get_db()
    plans = _plans_formation(db)
    base, i = slug, 2
    while slug in plans:
        slug, i = f"{base}-{i}", i + 1
    src = plans.get(request.form.get("source") or "", plans[formation.SLUG_DEFAUT])["data"]
    src = copy.deepcopy(src)
    src["titre"] = f"Plan de formation — {nom}"
    for sec in src.get("sections", []):
        if isinstance(sec.get("kicker"), str):
            sec["kicker"] = sec["kicker"].replace("OUVREUR ESPOIR", nom.upper())
    db.execute("INSERT INTO plans_formation (slug, nom, data) VALUES (%s,%s,%s)", (slug, nom, json.dumps(src, ensure_ascii=False)))
    db.commit()
    flash(f"Plan « {nom} » créé : adapte son contenu avec « Modifier ».", "success")
    return redirect(url_for("season_formation", p=slug))



@app.route("/season/attendus")
def season_attendus():
    """Fiche des attendus du club, un poste après l'autre : uniquement les attentes et leurs cibles
    (lues dans le barème), sans aucune statistique de joueur."""
    selected, ctx = _season_common("bareme")
    bar_full = _bareme_courant()
    fiches = []
    for p in bareme.POSTES:
        groupes = {}
        for crit, v in bar_full.get(p, {}).items():
            if crit not in bareme.CRITERES or not v or v[0] <= 0:
                continue
            nom = bareme.ATTENTE_DU_CRITERE.get(p, {}).get(crit) or "Autres"
            lib, typ = bareme.CRITERES[crit][0], bareme.CRITERES[crit][1]
            if crit in bareme.INVERSES:
                cible = f"le moins possible (0/10 à {_fmt_nb(v[1])} / 80 min)"
            elif typ == "pct":
                cible = f"{_fmt_nb(v[1])} %"
            else:
                cible = f"{_fmt_nb(v[1])} / 80 min"
            g = groupes.setdefault(nom, {"nom": nom, "poids": 0, "criteres": []})
            g["poids"] += v[0]
            g["criteres"].append({"label": lib, "cible": cible, "poids": v[0]})
        total = sum(g["poids"] for g in groupes.values()) or 1
        liste = sorted(groupes.values(), key=lambda g: -g["poids"])
        for g in liste:
            g["part"] = round(100 * g["poids"] / total)
            g["criteres"].sort(key=lambda c: -c["poids"])
        fiches.append({"poste": p, "libelle": PROFIL_LIBELLE.get(p, p), "attentes": liste})
    return render_template("season_attendus.html", fiches=fiches, non_mesurables=bareme.NON_MESURABLES, **ctx)


@app.route("/season/comparer")
def season_comparer():
    selected, ctx = _season_common("comparer")
    tabs = _season_player_tables(selected)
    noms = sorted({r["name"] for t in tabs.values() for r in t["rows"]}, key=str.casefold)
    ordre = list(STATS_POSTES)
    joueurs = [{"name": n, "poste": _poste_effectif(n) or "Sans poste"} for n in noms]
    joueurs.sort(key=lambda j: (ordre.index(j["poste"]) if j["poste"] in ordre else 99, j["name"].casefold()))
    a, b = request.args.get("a", ""), request.args.get("b", "")
    radar, erreur = None, None
    if a and b:
        if a == b:
            erreur = "Choisis deux joueurs différents."
        elif a not in noms or b not in noms:
            erreur = "Joueur introuvable dans les matchs sélectionnés."
        else:
            # Le poste de comparaison se choisit : un joueur peut évoluer à plusieurs postes
            # (2e / 3e ligne, talonneur en 3e ligne...). Par défaut, le poste du joueur A.
            poste_cmp = request.args.get("p") if request.args.get("p") in ordre else (_poste_effectif(a) or _poste_effectif(b))
            radar = _compare_radar(selected, a, b, poste_cmp)
            if radar.get("manque_minutes"):
                erreur = ("Minutes insuffisantes à ce poste pour comparer à 80 minutes (moins de 40 min cumulées "
                          f"sur la sélection : {radar['minutes'][0]} min et {radar['minutes'][1]} min). "
                          "Saisis les minutes dans la page Composition de chaque match.")
                radar = None
    return render_template("season_comparer.html", joueurs=joueurs, postes=ordre, a=a, b=b,
                           poste_choisi=request.args.get("p", ""), tous=bool(request.args.get("tous")),
                           radar=radar, erreur=erreur, display_name=_joueur_nom_affiche, **ctx)


def _season_match_rows(selected):
    """Une ligne de chiffres d'équipe par match sélectionné (mêmes calculs que la fiche
    match / la Review : score, essais, possession, occupation, touches, mêlées, discipline,
    break, offload, pertes de balle, points par entrée en zone Gold). Une valeur inconnue
    (match non tagué pour cet indicateur) vaut None : elle est ignorée dans les moyennes
    plutôt que comptée comme un faux zéro."""
    rows = []
    for m in selected:
        instances = m["instances"]
        own_points, adv_points, _src, own_tries, adv_tries = _resolve_match_score(m)
        ov = compute_new_convention_overview(instances) or {}
        gold = compute_zone_gold_log(instances, own_points=own_points, adverse_points=adv_points,
                                     overrides=(m.get("manual_stats") or {}).get("zone_gold")) or {}
        g_own, g_adv = gold.get("own") or {}, gold.get("adverse") or {}
        touches, melees = ov.get("touches") or {}, ov.get("melees") or {}
        poss, occ = ov.get("possession") or {}, ov.get("occupation") or {}
        bip = (ov.get("bip") or ov.get("ball_in_play") or {}).get("duration") or None
        disc, brk, off, pdb = (ov.get("discipline") or {}), (ov.get("break") or {}), (ov.get("offload") or {}), (ov.get("pdb") or {})
        has = bool(ov)
        rows.append({
            "id": m["id"], "date": m.get("match_date"), "opponent": m.get("opponent"),
            "own_points": own_points, "adverse_points": adv_points,
            "own_tries": own_tries, "adverse_tries": adv_tries,
            "ball_in_play": bip,
            "possession_own": poss.get("own_pct"), "possession_adverse": poss.get("adverse_pct"),
            "occupation_own": occ.get("own_pct"), "occupation_adverse": occ.get("adverse_pct"),
            "touches_own": (touches.get("own") or {}).get("pct"), "touches_adverse": (touches.get("adverse") or {}).get("pct"),
            "tqb_own": (touches.get("own") or {}).get("tqb_pct"), "tqb_adverse": (touches.get("adverse") or {}).get("tqb_pct"),
            "melees_own": (melees.get("own") or {}).get("pct"), "melees_adverse": (melees.get("adverse") or {}).get("pct"),
            "discipline_own": disc.get("own") if has else None, "discipline_adverse": disc.get("adverse") if has else None,
            "break_own": brk.get("own") if has else None, "break_adverse": brk.get("adverse") if has else None,
            "offload_own": off.get("own") if has else None, "offload_adverse": off.get("adverse") if has else None,
            "pdb_own": pdb.get("own") if has else None, "pdb_adverse": pdb.get("adverse") if has else None,
            "gain_line_own": (ov.get("gain_line") or {}).get("pct"),
            "snipers_own": (ov.get("plaquage") or {}).get("pct"),
            "points22_own": g_own.get("points_par_entree"), "points22_adverse": g_adv.get("points_par_entree"),
        })
    return rows


# (libellé, clé nous, clé adverse, décimales, suffixe, cumul affiché ?)
SEASON_METRICS = [
    ("Points", "own_points", "adverse_points", 1, "", True),
    ("Essais", "own_tries", "adverse_tries", 1, "", True),
    ("Possession", "possession_own", "possession_adverse", 1, " %", False),
    ("Occupation", "occupation_own", "occupation_adverse", 1, " %", False),
    ("Touches (conquête)", "touches_own", "touches_adverse", 1, " %", False),
    ("TQB (ballons de qualité)", "tqb_own", "tqb_adverse", 1, " %", False),
    ("Mêlées (conquête)", "melees_own", "melees_adverse", 1, " %", False),
    ("Disciplines", "discipline_own", "discipline_adverse", 1, "", True),
    ("Break", "break_own", "break_adverse", 1, "", True),
    ("Offloads", "offload_own", "offload_adverse", 1, "", True),
    ("Pertes de balle", "pdb_own", "pdb_adverse", 1, "", True),
    ("Points / entrée en 22", "points22_own", "points22_adverse", 2, "", False),
    ("Gain de ligne d'avantage", "gain_line_own", None, 1, " %", False),
    ("Réussite au plaquage (snipers)", "snipers_own", None, 1, " %", False),
]


def _avg_fmt(value, decimals, suffix=""):
    if value is None:
        return "—"
    return f"{value:.{decimals}f}".replace(".", ",") + suffix


def _mmss(seconds):
    seconds = int(round(seconds or 0))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _season_averages(rows):
    """Moyenne par match de chaque indicateur sur les matchs sélectionnés (les matchs où
    l'indicateur n'est pas disponible sont écartés ; « n » dit sur combien de matchs la
    moyenne est calculée)."""
    def stat(key):
        vals = [r[key] for r in rows if r.get(key) is not None]
        return {"avg": (sum(vals) / len(vals)) if vals else None, "sum": sum(vals) if vals else None, "n": len(vals)}
    out = []
    for label, k_own, k_adv, dec, suffix, cumul in SEASON_METRICS:
        own, adv = stat(k_own), (stat(k_adv) if k_adv else None)
        out.append({
            "label": label, "n": own["n"],
            "own": _avg_fmt(own["avg"], dec, suffix), "adverse": _avg_fmt(adv["avg"], dec, suffix) if adv else None,
            "own_total": _avg_fmt(own["sum"], 0) if cumul else None,
            "adverse_total": (_avg_fmt(adv["sum"], 0) if (cumul and adv) else None),
        })
    bip = [r["ball_in_play"] for r in rows if r.get("ball_in_play")]
    bip_avg = sum(bip) / len(bip) if bip else None
    return out, bip_avg, len(bip)


def _average_structs(items, n_total=None):
    """Moyenne par match de structures de stats imbriquées (dicts / listes de lignes
    {label|name, ...} / nombres). Une valeur absente (None) dans un match est ignorée ;
    les listes de lignes sont alignées par libellé ; les « top » par joueur sont cumulés
    puis divisés par le nombre de matchs. Les nombres sont arrondis à 1 décimale (2 pour
    les ratios et points par entrée)."""
    items = [i for i in items if i is not None]
    if not items:
        return None

    def _avg_nums(vals, key=""):
        vals = [v for v in vals if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if not vals:
            return None
        dec = 2 if ("ratio" in key or "points_par" in key) else 1
        v = round(sum(vals) / len(vals), dec)
        return int(v) if v == int(v) else v

    def rec(vals, key=""):
        vals = [v for v in vals if v is not None]
        if not vals:
            return None
        head = vals[0]
        if isinstance(head, bool):
            return any(vals)
        if isinstance(head, (int, float)):
            return _avg_nums(vals, key)
        if isinstance(head, dict):
            keys = []
            for v in vals:
                if isinstance(v, dict):
                    for k in v:
                        if k not in keys:
                            keys.append(k)
            return {k: rec([v.get(k) for v in vals if isinstance(v, dict)], str(k)) for k in keys}
        if isinstance(head, list):
            rows = [x for v in vals for x in v if isinstance(x, dict)]
            if rows and all("name" in r for r in rows):
                tot = {}
                for r in rows:
                    tot[r["name"]] = tot.get(r["name"], 0) + (r.get("snipers") or 0)
                n = n_total or len(vals)
                top = sorted(tot.items(), key=lambda kv: -kv[1])[:3]
                return [{"name": nm, "snipers": _avg_nums([c / n])} for nm, c in top]
            if rows and all("label" in r for r in rows):
                labels = []
                for r in rows:
                    if r["label"] not in labels:
                        labels.append(r["label"])
                return [rec([r for r in rows if r["label"] == lb], "") for lb in labels]
            return head
        return head

    return rec(items)


def _season_bundle(selected):
    return _cached_result("bundle", selected, lambda: _season_bundle_calc(selected), copy_result=False)


def _season_bundle_calc(selected):
    """Calculs match par match réutilisés par les pages saison (Review, Attaque, Défense)."""
    per = []
    for m in selected:
        own_points, adv_points, _s, own_tries, adv_tries = _resolve_match_score(m)
        zg = compute_zone_gold_log(m["instances"], own_points=own_points, adverse_points=adv_points,
                                   overrides=(m.get("manual_stats") or {}).get("zone_gold"))
        per.append({"m": m, "own_points": own_points, "adv_points": adv_points,
                    "own_tries": own_tries, "adv_tries": adv_tries, "zg": zg})
    return per


# Labels dont l'absence dans un match vient en général d'un tag pas encore posé (et non d'une
# vraie absence d'action) : ils faussent les cumuls saison, d'où l'avertissement.
SEASON_LABELS_SUIVIS = [("Cartouches", "JOUEURS OFF", "CARTOUCHES")]


def _season_warnings(selected):
    return _cached_result("warn", selected, lambda: _season_warnings_calc(selected))


def _season_warnings_calc(selected):
    """Avertit quand un label existe dans certains matchs sélectionnés mais pas dans d'autres."""
    if len(selected) < 2:
        return []
    presents = {nom: set() for nom, _g, _t in SEASON_LABELS_SUIVIS}
    for m in selected:
        for i in m.get("instances") or []:
            for lab in i.get("labels") or []:
                g, t = _normalize_tag(lab.get("group")), _normalize_tag(lab.get("text"))
                for nom, gg, tt in SEASON_LABELS_SUIVIS:
                    if g == gg and t == tt:
                        presents[nom].add(m["id"])
    out = []
    for nom, ids in presents.items():
        if ids and len(ids) < len(selected):
            manquants = [f"{m.get('match_date') or '?'} vs {m.get('opponent') or '?'}" for m in selected if m["id"] not in ids]
            out.append(f"« {nom} » n'est pas tagué dans : {' ; '.join(manquants)}. "
                       "Le cumul saison est sous-estimé pour ce critère (zéro faute de tag).")
    return out


def _season_common(tab):
    all_matches, selected, selected_ids, qs = _season_context()
    return selected, {
        "season_warnings": _season_warnings(selected),
        "season_mode": True, "season_tab": tab, "season_all_matches": all_matches,
        "season_selected_ids": sorted(selected_ids), "season_selected_count": len(selected),
        "match": _season_match_stub(len(selected)),
    }


def _season_match_stub(count):
    """Pseudo-match pour les gabarits de match : sert de titre et de blason."""
    return {"id": 0, "own_team": CLUB_NAME, "opponent": "Moyenne saison",
            "competition": f"Moyenne sur {count} match{'s' if count != 1 else ''}", "match_date": None}


@app.route("/season")
def season_home():
    return redirect(url_for("season_review", **{"m": request.args.getlist("m")}))


@app.route("/season/review")
def season_review():
    selected, ctx = _season_common("review")
    per = _season_bundle(selected)
    overviews = [compute_new_convention_overview(p["m"]["instances"]) for p in per]
    ov = _average_structs(overviews, len(selected))
    review = None
    if ov:
        zg = _average_structs([p["zg"] for p in per if p["zg"]], len(selected))
        own_pts = [p["own_points"] for p in per if p["own_points"] is not None]
        adv_pts = [p["adv_points"] for p in per if p["adv_points"] is not None]
        own_t = [p["own_tries"] for p in per if p["own_tries"] is not None]
        adv_t = [p["adv_tries"] for p in per if p["adv_tries"] is not None]
        avg = lambda v, d=1: round(sum(v) / len(v), d) if v else None
        score = {"own": _avg_fmt(avg(own_pts), 1) if own_pts else None,
                 "adverse": _avg_fmt(avg(adv_pts), 1) if adv_pts else None,
                 "own_tries": avg(own_t), "adverse_tries": avg(adv_t)}
        review = _build_review(ov, score, zg)
        if review:
            review["rows"] = [r for r in review["rows"]]
            review["assets"] = {
                "background": _review_background_url(),
                "own_crest": _club_crest_url(CLUB_NAME) or url_for("static", filename="logo.png"),
                "adverse_crest": None, "own_slug": _club_slug(CLUB_NAME), "adverse_slug": "",
            }
            durs = [(o.get("ball_in_play") or {}).get("duration") for o in overviews if o]
            durs = [d for d in durs if d]
            review["ball_in_play"] = _mmss(sum(durs) / len(durs)) if durs else None
    else:
        score = None
    evo = evo_svg = evo_tr_svg = None
    try:
        tls = [compute_score_timeline(p["m"]["instances"]) for p in per]
        finals = [(p["own_points"], p["adv_points"]) if p["own_points"] is not None and p["adv_points"] is not None else None for p in per]
        evo = compute_season_score_evolution(tls, finals)
        if evo:
            evo_svg, evo_tr_svg = render_season_score_svg(evo), render_season_tranches_svg(evo)
    except Exception:
        evo = evo_svg = evo_tr_svg = None
    return render_template("season_review.html", review=review, score=score, hide_adverse_crest=True,
                           evo=evo, evo_svg=evo_svg, evo_tr_svg=evo_tr_svg,
                           crest_next=url_for("season_review"), **ctx)


@app.route("/season/possessions")
def season_possessions():
    selected, ctx = _season_common("possessions")
    return render_template("season_possessions.html", poss=_possessions_reussite(selected), **ctx)


@app.route("/season/bilan-attaque")
def season_bilan_attaque():
    selected, ctx = _season_common("attaque")
    per = _season_bundle(selected)
    data = _average_structs([compute_bilan_attaque(p["m"]["instances"]) for p in per], len(selected))
    gold = _average_structs([(p["zg"] or {}).get("own") for p in per if p["zg"]], len(selected))
    gold_fmt = {
        "total": gold.get("total"), "ballons_perdus": gold.get("ballons_perdus"),
        "efficacite": _fmt_fr(gold.get("efficacite"), 1, " %"),
        "points_par_entree": _fmt_fr(gold.get("points_par_entree"), 2, always_decimals=True),
    } if gold else None
    return render_template("match_bilan_attaque.html",
                           data=data, zone_gold=gold_fmt, **ctx)


@app.route("/season/bilan-defense")
def season_bilan_defense():
    selected, ctx = _season_common("defense")
    per = _season_bundle(selected)
    data = _average_structs(
        [compute_bilan_defense(p["m"]["instances"], adverse_points=p["adv_points"], zone_gold=p["zg"])
         for p in per], len(selected))
    return render_template("match_bilan_defense.html",
                           data=data, **ctx)


@app.route("/season/zone-gold")
def season_zone_gold():
    selected, ctx = _season_common("zone_gold")
    per = [p for p in _season_bundle(selected) if p["zg"]]
    n = len(selected)
    data = {side: _average_structs([{k: v for k, v in p["zg"][side].items() if k != "rows"} for p in per], n)
            for side in ("own", "adverse")} if per else None
    detail = [{"id": p["m"]["id"], "date": p["m"].get("match_date"), "opponent": p["m"].get("opponent"),
               "own": {k: p["zg"]["own"].get(k) for k in ("total", "ballons_perdus", "efficacite", "points_par_entree")},
               "adverse": {k: p["zg"]["adverse"].get(k) for k in ("total", "ballons_perdus", "efficacite", "points_par_entree")}}
              for p in per]
    return render_template("season_zone_gold.html", data=data, detail=detail, fmt=_avg_fmt, **ctx)


@app.route("/season/csc")
def season_csc():
    selected, ctx = _season_common("csc")
    data = _average_structs([compute_csc(m["instances"]) for m in selected], len(selected))
    return render_template("match_csc.html", data=data, **ctx)


@app.route("/season/touches")
def season_touches():
    selected, ctx = _season_common("touches")
    rows = []
    for m in selected:
        d = compute_touches_page(m["instances"], (m.get("manual_stats") or {}).get("touches"))
        if not d:
            continue
        qb = [r["qb"] for r in d["rows"] if r["qb"] is not None]
        rows.append({"id": m["id"], "date": m.get("match_date"), "opponent": m.get("opponent"),
                     "total": d["total"], "gagnees": d["gagnees"], "pct": d["pct"],
                     "qb_pct": round(100 * sum(1 for x in qb if x) / len(qb), 1) if qb else None,
                     "tank_total": d["tank_total"], "tank_ratio": d["tank_ratio"], "tank_pct": d["tank_pct"]})
    def avg(key, dec=1):
        v = [r[key] for r in rows if r[key] is not None]
        return _avg_fmt(sum(v) / len(v), dec) if v else "—"
    tanks = sum(r["tank_total"] for r in rows)
    summary = {"n": len(rows), "total": avg("total"), "gagnees": avg("gagnees"),
               "pct": avg("pct"), "qb_pct": avg("qb_pct"),
               # Tank : totaux de la saison, pas une moyenne de pourcentages (un match à 1 touche ne pèse
               # pas autant qu'un match à 14).
               "tank_ratio": _avg_fmt(100 * tanks / sum(r["total"] for r in rows), 1) if rows else "—",
               "tank_pct": _avg_fmt(100 * sum(1 for m in selected for x in (compute_touches_page(m["instances"], (m.get("manual_stats") or {}).get("touches")) or {"rows": []})["rows"] if x["tank"]) / tanks, 1) if tanks else "—"}
    # Tableaux de détail de la saison (mêmes que la page d'un match, cumulés) : lanceurs, sauteurs, zones, tank.
    joueurs = {"lance": {}, "saut": {}}
    zones = {z: {"zone": z, "touches": 0, "gagnees": 0, "tanks": 0, "tanks_plus": 0, "tqb": 0, "tqb_plus": 0} for z in ("GOLD", "RUMBLE", "COP", "ROUGE")}
    par_match_zone = []
    tk_tot = tk_plus = n_touches = 0
    for m in selected:
        d = compute_touches_page(m["instances"], (m.get("manual_stats") or {}).get("touches"))
        if not d:
            continue
        n_touches += d["total"]
        tk_tot += d["tank_total"]
        tk_plus += d["tank_plus"]
        ligne = {"id": m["id"], "date": m.get("match_date"), "opponent": m.get("opponent"), "zones": {}}
        for z in d["zones"]:
            acc = zones[z["zone"]]
            for k in ("touches", "gagnees", "tanks", "tanks_plus", "tqb", "tqb_plus"):
                acc[k] += z[k]
            ligne["zones"][z["zone"]] = z
        par_match_zone.append(ligne)
        for r in (compute_player_ruck_table(m["instances"]) or {}).get("rows") or []:
            for cle, ok, ko in (("lance", "lancer_gagne", "lancer_perdu"), ("saut", "sauteur_plus", "sauteur_moins")):
                n_ok, n_ko = _v(r, ok), _v(r, ko)
                if n_ok + n_ko:
                    nom = _joueur_nom_affiche(r["name"])
                    e = joueurs[cle].setdefault(nom, {"name": nom, "ok": 0, "ko": 0})
                    e["ok"] += n_ok
                    e["ko"] += n_ko

    def _cl(dico):
        out = [{"name": e["name"], "ok": e["ok"], "ko": e["ko"], "tot": e["ok"] + e["ko"],
                "pct": round(100 * e["ok"] / (e["ok"] + e["ko"]))} for e in dico.values()]
        return sorted(out, key=lambda x: (-x["tot"], -x["pct"], x["name"]))
    zl = []
    for z in zones.values():
        z = dict(z)
        z["pct"] = round(100 * z["gagnees"] / z["touches"]) if z["touches"] else None
        z["tqb_pct"] = round(100 * z["tqb_plus"] / z["tqb"]) if z["tqb"] else None
        zl.append(z)
    detail = {"lanceurs": _cl(joueurs["lance"]), "sauteurs": _cl(joueurs["saut"]), "zones": zl,
              "par_match_zone": par_match_zone,
              "tank": {"total": tk_tot, "plus": tk_plus, "moins": tk_tot - tk_plus, "touches": n_touches,
                       "ratio": round(100 * tk_tot / n_touches, 1) if n_touches else None,
                       "pct": round(100 * tk_plus / tk_tot, 1) if tk_tot else None}}
    return render_template("season_touches.html", rows=rows, summary=summary, fmt=_avg_fmt, detail=detail, **ctx)


@app.route("/season/surfeurs")
def season_surfeurs():
    """Suivi de saison des surfeurs : nombre de touches saisies sur chaque match, en courbe."""
    selected, ctx = _season_common("surfeurs")
    rows = []
    cut = 14 if len(selected) <= 7 else 8
    for m in selected:
        n = len(_surfeurs_touches(m.get("manual_stats")))
        j = (m.get("journee") or "").strip()
        if j and not j.upper().startswith("J"):
            j = f"J{j}"
        rows.append({"id": m["id"], "total": n, "opponent": m.get("opponent") or "?",
                     "j": j, "name": (m.get("opponent") or "?")[:cut],
                     "crest": _club_crest_url(m.get("opponent")),
                     "title": match_title(m), "date": m.get("match_date")})
    rows.sort(key=lambda r: (r["date"] or "", r["id"]))
    saisis = [r["total"] for r in rows if r["total"]]
    W, H, L, R, T, B = 900, 360, 46, 20, 30, 90
    mx = max([r["total"] for r in rows] + [1])
    top = ((mx + 4) // 5) * 5 or 5
    PAD = 40  # marge intérieure pour que les points extrêmes ne touchent pas l'axe
    step = (W - L - R - 2 * PAD) / max(1, len(rows) - 1) if len(rows) > 1 else 0
    pts = []
    for i, r in enumerate(rows):
        x = L + PAD + (step * i if len(rows) > 1 else (W - L - R - 2 * PAD) / 2)
        y = T + (H - T - B) * (1 - r["total"] / top)
        pts.append({**r, "x": round(x, 1), "y": round(y, 1)})
    moyenne = round(sum(saisis) / len(saisis), 1) if saisis else None
    ymoy = round(T + (H - T - B) * (1 - moyenne / top), 1) if moyenne is not None else None
    grid = [{"v": v, "y": round(T + (H - T - B) * (1 - v / top), 1)} for v in range(0, top + 1, max(1, top // 5))]
    return render_template("season_surfeurs.html", pts=pts, grid=grid, moyenne=moyenne, ymoy=ymoy,
                           W=W, H=H, L=L, R=R, total=sum(saisis), **ctx)


def _discipline_joueurs_saison(selected):
    """Fautes par joueur sur la saison : exactement le calcul de la page Discipline (compute_discipline,
    corrections saisies à la main comprises), cumulé match par match. Trié du plus pénalisé au moins."""
    players = {}
    for m in selected:
        d = compute_discipline(m["instances"], m.get("row_order"), m.get("player_match_stats"),
                               m.get("composition"), (m.get("manual_stats") or {}).get("discipline"))
        for r in d["rows"]:
            p = players.setdefault(r["name"], {"name": r["name"], "fautes": 0, "jaunes": 0, "rouges": 0, "groupe": r["groupe"]})
            p["fautes"] += r["fautes"] or 0
            p["jaunes"] += 1 if r["carton"] == "J" else 0
            p["rouges"] += 1 if r["carton"] == "R" else 0
    return sorted((p for p in players.values() if p["fautes"] or p["jaunes"] or p["rouges"]),
                  key=lambda p: (-p["fautes"], -p["rouges"], -p["jaunes"], p["name"]))


_FAUTES_GROUPES = [("Attack", "Attaque"), ("Defence", "Défense"), ("Set Piece", "Conquête"), ("Other", "Autre")]


def _faute_type_canon(txt, groupe=None):
    """Nom commun d'un type de faute : les variantes de saisie (« Garde le ballon au sol »,
    « Ballon gardé au sol »…) tombent dans la même ligne du bilan. Regroupements voulus par Téo :
    tous les hors-jeu ensemble ; grattage / mains dans les rucks / mains au sol = « Grattage
    illicite » ; dans Conquête, tout ce qui parle de maul = « Maul » ; les cartons ne sont pas un
    type de faute (None)."""
    import re as _re
    import unicodedata as _ud
    t = _ud.normalize("NFKD", txt or "").encode("ascii", "ignore").decode().lower()
    t = _re.sub(r"[^a-z0-9 ]+", " ", t)
    t = " ".join(t.split())
    if not t:
        return None
    if "carton" in t or "jaune" in t or t in ("rouge", "cj", "cr"):
        return None
    if groupe == "Set Piece" and "maul" in t:
        return "Maul"
    if "hors jeu" in t or t.startswith("hj") or "offside" in t:
        return "Hors-jeu"
    if "gratt" in t or "ruck" in t or "truck" in t or t.startswith("main") or " main" in t:
        return "Grattage illicite"
    if "ballon" in t and ("sol" in t or "garde" in t):
        return "Ballon gardé au sol"
    if "melee" in t:
        return "Mêlée"
    if "maul" in t:
        if "ecroul" in t:
            return "Maul écroulé"
        if "lateral" in t:
            return "Entrée latérale au maul"
        if "def" in t:
            return "Maul (défense)"
        if "off" in t:
            return "Maul (attaque)"
        return "Maul"
    if "ruck" in t or "truck" in t:
        return "Main dans les rucks"
    if "zone" in t and "sort" in t:
        return "Ne sort pas de la zone"
    if "10" in t and "m" in t:
        return "Pas à 10 m"
    if "plaquage dangereux" in t:
        return "Plaquage dangereux"
    if "neck" in t:
        return "Neck roll"
    if "en avant" in t:
        return "En avant"
    if "soutien" in t:
        return "Soutien off"
    if "jumping" in t:
        return "Jumping"
    if "bras" in t:
        return "Prise du bras"
    return txt.strip()[:1].upper() + txt.strip()[1:]


def _fautes_par_groupe(selected):
    """Bilan saison des types de fautes par groupe (Attaque / Défense / Conquête / Autre) à partir
    des raisons saisies par catégorie sur la page Discipline de chaque match."""
    import re as _re
    groupes = {k: {"label": lab, "total": 0, "detail": 0, "types": {}} for k, lab in _FAUTES_GROUPES}
    sans_detail, matchs_avec = [], 0
    for m in selected:
        d = compute_discipline(m["instances"], m.get("row_order"), m.get("player_match_stats"),
                               m.get("composition"), (m.get("manual_stats") or {}).get("discipline"))
        if not d:
            continue
        a_detail = False
        for c in d["categories"]:
            g = groupes.get(c["label"])
            if g is None:
                continue
            g["total"] += c["count"] or 0
            for r in c.get("reasons") or []:
                r = _re.sub(r"^\s*x\s+", "", r.strip())
                mm = _re.search(r"\s+x\s*(\d+)\s*$", r)
                n = int(mm.group(1)) if mm else 1
                nom = _faute_type_canon(r[:mm.start()] if mm else r, c["label"])
                if nom:
                    g["types"][nom] = g["types"].get(nom, 0) + n
                    g["detail"] += n
                    a_detail = True
        if a_detail:
            matchs_avec += 1
        else:
            sans_detail.append(m.get("opponent") or "?")
    total = sum(g["total"] for g in groupes.values())
    out = []
    for k, _lab in _FAUTES_GROUPES:
        g = groupes[k]
        types = sorted(g["types"].items(), key=lambda kv: (-kv[1], kv[0]))
        mx = max([v for _n, v in types] + [1])
        out.append({"label": g["label"], "total": g["total"],
                    "pct": round(100 * g["total"] / total) if total else 0,
                    "non_detaille": max(0, g["total"] - g["detail"]),
                    "types": [{"nom": n, "n": v, "w": round(100 * v / mx)} for n, v in types]})
    return {"groupes": out, "total": total, "sans_detail": sans_detail, "matchs_avec": matchs_avec}


@app.route("/season/discipline")
def season_discipline():
    selected, ctx = _season_common("discipline")
    n = len(selected)
    team = {"own": [], "adverse": []}
    periods = {"own": {}, "adverse": {}}
    cats = {}
    for m in selected:
        d = compute_discipline(m["instances"], m.get("row_order"), m.get("player_match_stats"),
                               m.get("composition"), (m.get("manual_stats") or {}).get("discipline"))
        for side in ("own", "adverse"):
            if d["team"].get(side) is not None:
                team[side].append(d["team"][side])
            for q, v in d["par_periode"][side].items():
                periods[side].setdefault(q, []).append(v)
        for c in d["categories"]:
            cats.setdefault(c["label"], []).append(c["count"] or 0)
    players = {p["name"]: p for p in _discipline_joueurs_saison(selected)}
    mean = lambda v: round(sum(v) / len(v), 1) if v else None
    quarters = ["0-20", "20-40", "40-60", "60-80"]
    par_periode = {side: {q: mean(periods[side].get(q, [])) or 0 for q in quarters} for side in periods}
    rows = []
    for p in sorted(players.values(), key=lambda p: -p["fautes"]):
        if not (p["fautes"] or p["jaunes"] or p["rouges"]):
            continue
        rows.append({"name": p["name"], "groupe": p["groupe"], "fautes": round(p["fautes"] / n, 1) if n else 0,
                     "total": p["fautes"], "jaunes": p["jaunes"], "rouges": p["rouges"]})
    group_avg = lambda g: round(sum(p["fautes"] for p in players.values() if p["groupe"] == g) / n, 1) if n else 0
    # Suivi match après match : mêmes données que la page Discipline d'un match.
    suivi = []
    for m in selected:
        counts = compute_team_discipline_counts(m["instances"])
        if not counts:
            continue
        opp = m.get("opponent") or "?"
        words = opp.split()
        short = opp if len(opp) <= 5 else ("".join(w[0] for w in words) if len(words) > 1 else opp[:3])
        suivi.append({"id": m["id"], "opponent": opp, "short": short.upper(), "own": counts["own"],
                      "adverse": counts["adverse"], "crest": _club_crest_url(m.get("opponent")), "current": False})
    data = {
        "team": {k: mean(v) for k, v in team.items()},
        "par_periode": par_periode,
        "premiere_mi_temps": round(par_periode["own"]["0-20"] + par_periode["own"]["20-40"], 1),
        "rows": rows,
        "avants": group_avg("avants"), "trois_quarts": group_avg("3/4"),
        "avants_cumul": sum(p["fautes"] for p in players.values() if p["groupe"] == "avants"),
        "trois_quarts_cumul": sum(p["fautes"] for p in players.values() if p["groupe"] == "3/4"),
        "joueurs_cumul": sum(p["fautes"] for p in players.values()),
        "joueurs_total": round(sum(p["fautes"] for p in players.values()) / n, 1) if n else 0,
        "categories": [{"label": k, "count": mean(v) or 0} for k, v in cats.items()],
    }
    assets = {"own_crest": url_for("static", filename="logo.png"), "adverse_crest": None}
    return render_template("season_discipline.html", data=data, suivi=suivi, assets=assets, fmt=_avg_fmt,
                           fautes_groupes=_fautes_par_groupe(selected),
                           cartons={"jaunes": sum(p["jaunes"] for p in players.values()),
                                    "rouges": sum(p["rouges"] for p in players.values())},
                           cartons_joueurs=sorted(
                               ({"name": p["name"], "jaunes": p["jaunes"], "rouges": p["rouges"],
                                 "total": p["jaunes"] + p["rouges"]}
                                for p in players.values() if p["jaunes"] or p["rouges"]),
                               key=lambda c: (-c["total"], -c["rouges"], c["name"])), **ctx)


@app.route("/season/entrainement", methods=["GET", "POST"])
def season_entrainement():
    if request.method == "POST":
        if not session.get("is_admin"):
            flash("Connecte-toi pour enregistrer une séance.", "error")
            return redirect(url_for("login", next=request.path))
        session_date = request.form.get("session_date", "").strip()
        if not session_date:
            flash("Merci d'indiquer une date de séance.", "error")
            return redirect(url_for("season_entrainement"))
        items = []
        for cat_name, subcats in TRAINING_TAXONOMY.items():
            for subcat_name, elements in subcats.items():
                for element in elements:
                    check_field = f"item::{cat_name}::{subcat_name}::{element}"
                    if not request.form.get(check_field):
                        continue
                    minutes_raw = request.form.get(f"minutes::{cat_name}::{subcat_name}::{element}", "").strip()
                    minutes = int(minutes_raw) if minutes_raw.isdigit() else None
                    items.append({
                        "category": cat_name, "subcategory": subcat_name,
                        "element": element, "minutes": minutes,
                    })
        if not items:
            flash("Sélectionne au moins un élément travaillé lors de la séance.", "error")
            return redirect(url_for("season_entrainement"))
        db = get_db()
        db.execute(
            "INSERT INTO training_sessions (created_at, session_date, items_json) VALUES (%s, %s, %s)",
            (datetime.utcnow().isoformat(), session_date, json.dumps(items)),
        )
        db.commit()
        flash("Séance enregistrée.", "success")
        return redirect(url_for("season_entrainement"))
    sessions = _load_training_sessions()
    weeks = group_training_sessions_by_period(sessions, "week")
    months = group_training_sessions_by_period(sessions, "month")
    return render_template(
        "season_entrainement.html", weeks=weeks, months=months, sessions=sessions, taxonomy=TRAINING_TAXONOMY,
        today=datetime.utcnow().strftime("%Y-%m-%d"),
    )


@app.route("/season/entrainement/<int:session_id>/delete", methods=["POST"])
@admin_required
def delete_training_session(session_id):
    db = get_db()
    db.execute("DELETE FROM training_sessions WHERE id = %s", (session_id,))
    db.commit()
    flash("Séance supprimée.", "success")
    return redirect(url_for("season_entrainement"))


# Extensions qu'un navigateur sait afficher directement (bouton « Aperçu » + ouverture dans un
# nouvel onglet) et icône affichée par type de fichier dans les listes de documents.
DOC_INLINE_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "gif", "webp", "svg", "mp4", "mov", "webm", "txt", "csv"}
DOC_TYPE_ICONS = {
    "pdf": "📕", "doc": "📘", "docx": "📘", "xls": "📗", "xlsx": "📗", "csv": "📗",
    "ppt": "📙", "pptx": "📙", "png": "🖼️", "jpg": "🖼️", "jpeg": "🖼️", "gif": "🖼️", "webp": "🖼️", "svg": "🖼️",
    "mp4": "🎞️", "mov": "🎞️", "webm": "🎞️", "txt": "📄", "zip": "🗜️",
}


def _doc_ext(filename):
    return (filename or "").rsplit(".", 1)[-1].lower() if "." in (filename or "") else ""


def _doc_icon(doc):
    if doc["kind"] == "link":
        return "🔗"
    return DOC_TYPE_ICONS.get(_doc_ext(doc["filename"]), "📄")


def _doc_can_delete(row):
    """L'admin supprime tout ; un membre du staff supprime ce qu'il a déposé lui-même."""
    if session.get("is_admin"):
        return True
    email = session.get("user_email", "")
    return bool(email) and (row.get("uploaded_by") or row.get("created_by")) == email


def _folder_or_404(db, folder_id):
    folder = db.execute("SELECT * FROM doc_folders WHERE id = %s", (folder_id,)).fetchone()
    if not folder:
        abort(404)
    return folder


def _folder_breadcrumb(db, folder):
    """Remonte la chaîne des parents pour afficher le fil d'Ariane."""
    crumbs = []
    current = folder
    while current:
        crumbs.append(current)
        current = (
            db.execute("SELECT * FROM doc_folders WHERE id = %s", (current["parent_id"],)).fetchone()
            if current["parent_id"] else None
        )
    return list(reversed(crumbs))


def _human_size(size_bytes):
    if not size_bytes:
        return ""
    if size_bytes < 1024:
        return f"{size_bytes} o"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.0f} Ko"
    return f"{size_bytes / (1024 * 1024):.1f} Mo"


@app.route("/documents")
@app.route("/documents/dossier/<int:folder_id>")
def documents(folder_id=None):
    db = get_db()
    folder = _folder_or_404(db, folder_id) if folder_id else None
    breadcrumb = _folder_breadcrumb(db, folder) if folder else []
    if folder_id:
        subfolders = db.execute(
            "SELECT * FROM doc_folders WHERE parent_id = %s ORDER BY name", (folder_id,)
        ).fetchall()
        docs = db.execute(
            """SELECT id, folder_id, kind, filename, mimetype, size_bytes, url, title,
                      uploaded_by, uploaded_at, visibility, shared_group_id, shared_player_id
               FROM documents WHERE folder_id = %s
               ORDER BY uploaded_at DESC, id DESC""",
            (folder_id,),
        ).fetchall()
    else:
        subfolders = db.execute(
            "SELECT * FROM doc_folders WHERE parent_id IS NULL ORDER BY name"
        ).fetchall()
        docs = db.execute(
            """SELECT id, folder_id, kind, filename, mimetype, size_bytes, url, title,
                      uploaded_by, uploaded_at, visibility, shared_group_id, shared_player_id
               FROM documents WHERE folder_id IS NULL
               ORDER BY uploaded_at DESC, id DESC"""
        ).fetchall()
    # Nombre d'éléments par sous-dossier (dossiers enfants + documents) pour l'affichage.
    counts = {}
    for sub in subfolders:
        n_docs = db.execute(
            "SELECT COUNT(*) AS n FROM documents WHERE folder_id = %s", (sub["id"],)
        ).fetchone()["n"]
        n_dirs = db.execute(
            "SELECT COUNT(*) AS n FROM doc_folders WHERE parent_id = %s", (sub["id"],)
        ).fetchone()["n"]
        counts[sub["id"]] = n_docs + n_dirs
    groups = db.execute("SELECT id, name FROM player_groups ORDER BY name").fetchall()
    players = db.execute(
        "SELECT id, first_name, last_name FROM players ORDER BY last_name, first_name"
    ).fetchall()
    groups_by_id = {g["id"]: g["name"] for g in groups}
    players_by_id = {p["id"]: f"{p['first_name']} {p['last_name']}" for p in players}
    docs_view = []
    for d in docs:
        d = dict(d)
        d["icon"] = _doc_icon(d)
        d["ext"] = _doc_ext(d["filename"])
        d["inline"] = d["kind"] == "file" and d["ext"] in DOC_INLINE_EXTENSIONS
        d["size_human"] = _human_size(d["size_bytes"])
        d["can_delete"] = _doc_can_delete(d)
        d["date_human"] = (d["uploaded_at"] or "")[:10]
        if d["visibility"] == "players":
            d["sharing_label"] = "👥 Tous les joueurs"
        elif d["visibility"] == "group":
            d["sharing_label"] = f"👥 Groupe : {groups_by_id.get(d['shared_group_id'], '?')}"
        elif d["visibility"] == "player":
            d["sharing_label"] = f"👤 {players_by_id.get(d['shared_player_id'], '?')}"
        else:
            d["sharing_label"] = None
        docs_view.append(d)
    return render_template(
        "documents.html", folder=folder, breadcrumb=breadcrumb,
        subfolders=subfolders, folder_counts=counts, docs=docs_view,
        can_delete_folder={s["id"]: _doc_can_delete(dict(s)) for s in subfolders},
        player_groups=groups, players=players,
    )


@app.route("/documents/dossier", methods=["POST"])
def documents_create_folder():
    name = request.form.get("name", "").strip()
    parent_id = request.form.get("parent_id") or None
    if not name:
        flash("Merci d'indiquer un nom de dossier.", "error")
    else:
        db = get_db()
        db.execute(
            "INSERT INTO doc_folders (name, parent_id, created_by, created_at) VALUES (%s, %s, %s, %s)",
            (name, parent_id, session.get("user_email", ""), datetime.utcnow().isoformat()),
        )
        db.commit()
        flash(f"Dossier « {name} » créé.", "success")
    return redirect(url_for("documents", folder_id=parent_id) if parent_id else url_for("documents"))


def _read_sharing_fields(form):
    """Lit les 3 champs du formulaire de partage (documents.html) : 'visibility' vaut
    'staff' (par défaut, comportement historique — jamais visible aux joueurs), 'players'
    (tous les joueurs), 'group' (un groupe précis, avec shared_group_id) ou 'player' (un
    joueur précis, avec shared_player_id)."""
    visibility = form.get("visibility") or "staff"
    if visibility not in ("staff", "players", "group", "player"):
        visibility = "staff"
    shared_group_id = form.get("shared_group_id") or None
    shared_player_id = form.get("shared_player_id") or None
    if visibility != "group":
        shared_group_id = None
    if visibility != "player":
        shared_player_id = None
    return visibility, shared_group_id, shared_player_id


@app.route("/documents/upload", methods=["POST"])
def documents_upload():
    folder_id = request.form.get("folder_id") or None
    files = [f for f in request.files.getlist("files") if f and f.filename]
    if not files:
        flash("Merci de sélectionner au moins un fichier.", "error")
        return redirect(url_for("documents", folder_id=folder_id) if folder_id else url_for("documents"))
    visibility, shared_group_id, shared_player_id = _read_sharing_fields(request.form)
    db = get_db()
    saved = 0
    for file in files:
        payload = file.read()
        if not payload:
            continue
        db.execute(
            """INSERT INTO documents
               (folder_id, kind, filename, mimetype, size_bytes, data, uploaded_by, uploaded_at,
                visibility, shared_group_id, shared_player_id)
               VALUES (%s, 'file', %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (
                folder_id, file.filename,
                file.mimetype or "application/octet-stream",
                len(payload), psycopg2.Binary(payload),
                session.get("user_email", ""), datetime.utcnow().isoformat(),
                visibility, shared_group_id, shared_player_id,
            ),
        )
        saved += 1
    db.commit()
    flash(f"{saved} fichier{'s' if saved > 1 else ''} déposé{'s' if saved > 1 else ''}.", "success")
    return redirect(url_for("documents", folder_id=folder_id) if folder_id else url_for("documents"))


@app.route("/documents/lien", methods=["POST"])
def documents_add_link():
    folder_id = request.form.get("folder_id") or None
    title = request.form.get("title", "").strip()
    url = request.form.get("url", "").strip()
    if not url or not (url.startswith("http://") or url.startswith("https://")):
        flash("Merci de coller un lien complet (commençant par http:// ou https://).", "error")
    else:
        visibility, shared_group_id, shared_player_id = _read_sharing_fields(request.form)
        db = get_db()
        db.execute(
            """INSERT INTO documents (folder_id, kind, url, title, uploaded_by, uploaded_at,
                                       visibility, shared_group_id, shared_player_id)
               VALUES (%s, 'link', %s, %s, %s, %s, %s, %s, %s)""",
            (folder_id, url, title or url, session.get("user_email", ""), datetime.utcnow().isoformat(),
             visibility, shared_group_id, shared_player_id),
        )
        db.commit()
        flash("Lien ajouté.", "success")
    return redirect(url_for("documents", folder_id=folder_id) if folder_id else url_for("documents"))


def _serve_document(doc_id, inline):
    db = get_db()
    doc = db.execute("SELECT * FROM documents WHERE id = %s", (doc_id,)).fetchone()
    if not doc or doc["kind"] != "file":
        abort(404)
    data = bytes(doc["data"])
    disposition = "inline" if inline else "attachment"
    filename = (doc["filename"] or "document").replace('"', "")
    return Response(
        data,
        mimetype=doc["mimetype"] or "application/octet-stream",
        headers={
            "Content-Disposition": f'{disposition}; filename="{filename}"',
            "Content-Length": str(len(data)),
        },
    )


@app.route("/documents/<int:doc_id>/telecharger")
def documents_download(doc_id):
    return _serve_document(doc_id, inline=False)


@app.route("/documents/<int:doc_id>/apercu")
def documents_preview(doc_id):
    return _serve_document(doc_id, inline=True)


@app.route("/documents/<int:doc_id>/supprimer", methods=["POST"])
def documents_delete(doc_id):
    db = get_db()
    doc = db.execute(
        "SELECT id, folder_id, kind, filename, title, uploaded_by FROM documents WHERE id = %s",
        (doc_id,),
    ).fetchone()
    if not doc:
        abort(404)
    if not _doc_can_delete(dict(doc)):
        flash("Tu ne peux supprimer que tes propres dépôts (ou demande à l'admin).", "error")
    else:
        db.execute("DELETE FROM documents WHERE id = %s", (doc_id,))
        db.commit()
        flash("Document supprimé.", "success")
    folder_id = doc["folder_id"]
    return redirect(url_for("documents", folder_id=folder_id) if folder_id else url_for("documents"))


@app.route("/documents/dossier/<int:folder_id>/supprimer", methods=["POST"])
def documents_delete_folder(folder_id):
    db = get_db()
    folder = _folder_or_404(db, folder_id)
    parent_id = folder["parent_id"]
    if not _doc_can_delete(dict(folder)):
        flash("Tu ne peux supprimer que les dossiers que tu as créés (ou demande à l'admin).", "error")
        return redirect(url_for("documents", folder_id=folder_id))
    n_docs = db.execute(
        "SELECT COUNT(*) AS n FROM documents WHERE folder_id = %s", (folder_id,)
    ).fetchone()["n"]
    n_dirs = db.execute(
        "SELECT COUNT(*) AS n FROM doc_folders WHERE parent_id = %s", (folder_id,)
    ).fetchone()["n"]
    if (n_docs or n_dirs) and not session.get("is_admin"):
        flash("Ce dossier n'est pas vide : seul l'admin peut le supprimer avec son contenu.", "error")
        return redirect(url_for("documents", folder_id=folder_id))
    db.execute("DELETE FROM doc_folders WHERE id = %s", (folder_id,))
    db.commit()
    flash(f"Dossier « {folder['name']} » supprimé.", "success")
    return redirect(url_for("documents", folder_id=parent_id) if parent_id else url_for("documents"))


@app.route("/documents/dossier/<int:folder_id>/renommer", methods=["POST"])
def documents_rename_folder(folder_id):
    db = get_db()
    folder = _folder_or_404(db, folder_id)
    name = request.form.get("name", "").strip()
    if not name:
        flash("Merci d'indiquer un nom de dossier.", "error")
    elif not _doc_can_delete(dict(folder)):
        flash("Tu ne peux renommer que les dossiers que tu as créés (ou demande à l'admin).", "error")
    else:
        db.execute("UPDATE doc_folders SET name = %s WHERE id = %s", (name, folder_id))
        db.commit()
        flash("Dossier renommé.", "success")
    return redirect(url_for("documents", folder_id=folder_id))

# ---------------------------------------------------------------------------
# ESPACE JOUEUR — un joueur connecté n'a accès qu'à 3 pages : son planning (le
# calendrier du staff, en lecture seule), les documents qui lui sont partagés
# (par lui-même, par son groupe, ou par le staff pour tous les joueurs), et ses
# propres statistiques individuelles cumulées sur la saison. Voir
# PLAYER_ALLOWED_ENDPOINTS / gate_player_access() en haut du fichier pour le
# garde-fou qui empêche l'accès à tout le reste du site.
# ---------------------------------------------------------------------------


def _normalize_name(s):
    """Nettoie un nom pour une comparaison automatique fiable entre l'orthographe du
    fichier Excel du club et celle tapée dans Sportscode (accents, casse, tirets,
    espaces peuvent différer légèrement) : enlève les accents, passe en minuscules, ne
    garde que lettres et chiffres."""
    normalized = unicodedata.normalize("NFKD", s or "")
    normalized = "".join(c for c in normalized if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", normalized.lower())


def _current_player(db):
    """Renvoie la ligne 'players' du joueur actuellement connecté, ou None (compte
    staff/admin, ou session invalide)."""
    if not session.get("is_player"):
        return None
    return db.execute("SELECT * FROM players WHERE id = %s", (session.get("player_id"),)).fetchone()


def _doc_visible_to_player(doc, player):
    """Un document n'est visible à un joueur que si le staff l'a explicitement partagé
    avec lui : avec tous les joueurs, avec son groupe, ou avec lui précisément. Jamais
    les documents restés en visibilité 'staff' (comportement par défaut, historique)."""
    vis = doc.get("visibility") or "staff"
    if vis == "players":
        return True
    if vis == "group":
        return player.get("group_id") is not None and doc.get("shared_group_id") == player.get("group_id")
    if vis == "player":
        return doc.get("shared_player_id") == player.get("id")
    return False


def _match_player_stats_name(player, instances):
    """Correspondance automatique stricte entre le nom du joueur (fichier Excel du club)
    et le nom codé dans Sportscode (qui ne contient que le NOM DE FAMILLE, voir
    SQUAD_ROSTER dans parser.py). On compare les noms normalisés (sans accents/casse/
    ponctuation) : si le nom de famille du joueur correspond à un nom codé dans les
    matchs de la saison, on l'utilise. Sinon, la page affiche un message plutôt que des
    statistiques erronées. NB : 2 joueurs qui partagent exactement le même nom de famille
    ne peuvent pas être distingués automatiquement par ce système (rare, mais possible)."""
    attack = compute_player_attack_table(instances)
    defense = compute_player_defense_table(instances)
    ruck = compute_player_ruck_table(instances)
    coded_names = {r["name"] for r in attack["rows"]} | {r["name"] for r in defense["rows"]} | {r["name"] for r in ruck["rows"]}
    target = _normalize_name(player["last_name"])
    for coded in coded_names:
        if _normalize_name(coded) == target:
            return coded
    return None


@app.route("/mon-espace")
def player_home():
    db = get_db()
    player = _current_player(db)
    if not player:
        abort(404)
    return render_template("player_home.html", player=player)


@app.route("/mes-documents")
def player_documents():
    db = get_db()
    player = _current_player(db)
    if not player:
        abort(404)
    docs = db.execute(
        """SELECT id, kind, filename, mimetype, size_bytes, url, title, uploaded_by, uploaded_at
           FROM documents
           WHERE visibility = 'players'
              OR (visibility = 'group' AND shared_group_id = %s)
              OR (visibility = 'player' AND shared_player_id = %s)
           ORDER BY uploaded_at DESC, id DESC""",
        (player["group_id"], player["id"]),
    ).fetchall()
    docs_view = []
    for d in docs:
        d = dict(d)
        d["icon"] = _doc_icon(d)
        d["ext"] = _doc_ext(d["filename"])
        d["inline"] = d["kind"] == "file" and d["ext"] in DOC_INLINE_EXTENSIONS
        d["size_human"] = _human_size(d["size_bytes"])
        d["date_human"] = (d["uploaded_at"] or "")[:10]
        docs_view.append(d)
    return render_template("player_documents.html", docs=docs_view, player=player)


def _serve_player_document(doc_id, inline):
    db = get_db()
    player = _current_player(db)
    if not player:
        abort(404)
    doc = db.execute("SELECT * FROM documents WHERE id = %s", (doc_id,)).fetchone()
    if not doc or doc["kind"] != "file" or not _doc_visible_to_player(dict(doc), dict(player)):
        abort(404)
    data = bytes(doc["data"])
    disposition = "inline" if inline else "attachment"
    filename = (doc["filename"] or "document").replace('"', "")
    return Response(
        data,
        mimetype=doc["mimetype"] or "application/octet-stream",
        headers={
            "Content-Disposition": f'{disposition}; filename="{filename}"',
            "Content-Length": str(len(data)),
        },
    )


@app.route("/mes-documents/<int:doc_id>/telecharger")
def player_document_download(doc_id):
    return _serve_player_document(doc_id, inline=False)


@app.route("/mes-documents/<int:doc_id>/apercu")
def player_document_preview(doc_id):
    return _serve_player_document(doc_id, inline=True)


def _player_stats_sheet_context(player):
    """Fiche de stats individuelles d'un joueur (cumul sur les matchs sélectionnés) : sert à
    « Mes stats » (côté joueur) et au cahier d'entraînement (côté staff)."""
    matches_with_instances, selected, selected_ids, qs = _season_context()
    instances = _season_instances(selected)
    matched_name = _match_player_stats_name(player, instances) if instances else None
    attack_row = defense_row = ruck_row = bilan_row = None
    matches_played = 0
    if matched_name:
        comparison = compute_player_comparison(instances, matched_name, matched_name)
        attack_row = comparison["attack_rows"][0]
        defense_row = comparison["defense_rows"][0]
        ruck_row = comparison["ruck_rows"][0]
        bilan_row = comparison["bilan_rows"][0]
        matches_played = sum(
            1 for m in selected
            if any(i["kind"] == "player" and i["code_raw"] == matched_name for i in m["instances"])
        )
    return {
        "matched_name": matched_name,
        "attack": attack_row, "defense": defense_row, "ruck": ruck_row, "bilan": bilan_row,
        "matches_played": matches_played, "total_matches": len(matches_with_instances),
    }


@app.route("/mes-stats")
def player_stats():
    db = get_db()
    player = _current_player(db)
    if not player:
        abort(404)
    return render_template("player_stats.html", player=player, **_player_stats_sheet_context(player))


@app.route("/mes-evaluations")
def player_evaluations():
    """P.P.I.D du joueur connecté : historique rugby + physique renseigné par le staff, et
    formulaire pour sa propre auto-évaluation physique (seule partie modifiable côté
    joueur — voir player_ppid_auto_update). Reprend numériquement ce que le club envoyait
    jusque-là par WhatsApp/Hudl."""
    db = get_db()
    player = _current_player(db)
    if not player:
        abort(404)
    rugby_evals = [
        _ppid_rugby_row_view(r) for r in db.execute(
            "SELECT * FROM ppid_rugby_evals WHERE player_id = %s ORDER BY eval_date DESC NULLS LAST, id DESC",
            (player["id"],),
        ).fetchall()
    ]
    physical_evals = [
        _ppid_physical_row_view(r) for r in db.execute(
            "SELECT * FROM ppid_physical_evals WHERE player_id = %s ORDER BY eval_date DESC NULLS LAST, id DESC",
            (player["id"],),
        ).fetchall()
    ]
    entretiens = [
        _ppid_entretien_row_view(r) for r in db.execute(
            "SELECT * FROM ppid_entretiens WHERE player_id = %s ORDER BY entretien_date DESC, id DESC",
            (player["id"],),
        ).fetchall()
    ]
    _ppid_compute_trends(rugby_evals, PPID_RUGBY_CATEGORY_KEYS, lambda r: r.get("note"))
    _ppid_compute_trends(physical_evals, [key for key, _label in PPID_PHYSICAL_CATEGORIES], lambda r: r.get("coach"))
    # Voir cahier_charges() : mêmes tableaux croisés critères × périodes, ordre chronologique
    # croissant pour les colonnes (gauche = le plus ancien, comme dans le fichier du manager).
    rugby_evals_asc = sorted(rugby_evals, key=lambda e: e.get("eval_date") or (e.get("created_at") or ""))
    physical_evals_asc = sorted(physical_evals, key=lambda e: e.get("eval_date") or (e.get("created_at") or ""))
    return render_template(
        "player_evaluations.html", player=player, rugby_evals=rugby_evals, physical_evals=physical_evals,
        rugby_evals_asc=rugby_evals_asc, physical_evals_asc=physical_evals_asc,
        entretiens=entretiens, ppid_timeline=_ppid_timeline(rugby_evals, physical_evals, entretiens),
        ppid_rugby_categories=_ppid_rugby_categories_for_position(player.get("ppid_position")),
        ppid_rugby_legacy=_ppid_rugby_legacy_rows(rugby_evals),
        ppid_rugby_common=PPID_RUGBY_COMMON_CATEGORIES,
        ppid_physical_categories=PPID_PHYSICAL_CATEGORIES,
        ppid_physical_notes=PPID_PHYSICAL_NOTES,
        ppid_profil_rows=PPID_PROFIL_ROWS,
        ppid_profil_par_poste=PPID_PROFIL_PAR_POSTE,
    )


@app.route("/mes-evaluations/physique/<int:eval_id>/auto", methods=["POST"])
def player_ppid_auto_update(eval_id):
    db = get_db()
    player = _current_player(db)
    if not player:
        abort(404)
    row = db.execute(
        "SELECT * FROM ppid_physical_evals WHERE id = %s AND player_id = %s", (eval_id, player["id"]),
    ).fetchone()
    if not row:
        abort(404)
    ratings = _ppid_physical_auto_ratings_from_form(request.form, row["ratings"])
    db.execute(
        "UPDATE ppid_physical_evals SET ratings = %s, updated_at = %s WHERE id = %s",
        (ratings, datetime.utcnow().isoformat(), eval_id),
    )
    db.commit()
    flash("Ton auto-évaluation a été enregistrée.", "success")
    return redirect(url_for("player_evaluations"))

# ---------------------------------------------------------------------------
# ANALYSE VIDÉO — page d'entrée du pôle qui regroupe tout ce qui existait sur
# le site avant l'ajout des espaces Documents / Calendrier / Cahier des charges
# (Matchs, Bilan de saison, Adversaires, Tendances, Prochain match, Effectif).
# ---------------------------------------------------------------------------


@app.route("/analyse-video")
def analyse_video():
    return render_template("analyse_video.html")

# ---------------------------------------------------------------------------
# CALENDRIER — agenda d'événements du staff (réunions, déplacements, rendez-vous
# médicaux...), distinct des matchs/entraînements gérés ailleurs sur le site.
# Règles identiques à l'espace Documents : tout le staff ajoute, chacun gère ses
# propres événements, l'admin gère tout ; invisible en mode démo.
# ---------------------------------------------------------------------------


def _cal_can_edit(row):
    """Réutilise la même règle que les documents : admin = tout, sinon = ses propres
    événements uniquement (comparaison sur created_by)."""
    return _doc_can_delete(dict(row))


def _cal_event_json(row):
    r = dict(row)
    return {
        "id": r["id"],
        "title": r["title"],
        "description": r.get("description") or "",
        "event_date": r["event_date"],
        "event_time": r.get("event_time") or "",
        "created_by": r.get("created_by") or "",
        "can_edit": _cal_can_edit(r),
    }


@app.route("/calendrier")
def calendrier():
    # La page est rendue côté client (vue Jour / Semaine / Mois interactive, façon iPhone) :
    # ce endpoint ne fait que servir le squelette HTML + la date du jour. Les événements
    # sont chargés en JSON via /calendrier/api/events selon la période affichée.
    today = datetime.utcnow().strftime("%Y-%m-%d")
    return render_template("calendrier.html", today=today)


@app.route("/calendrier/api/events")
def calendrier_api_events():
    """Renvoie les événements dans une période [start, end] (AAAA-MM-JJ, bornes incluses).
    Sans paramètres, renvoie tout (utilisé en secours)."""
    start = request.args.get("start", "").strip()
    end = request.args.get("end", "").strip()
    db = get_db()
    if start and end:
        rows = db.execute(
            "SELECT * FROM calendar_events WHERE event_date >= %s AND event_date <= %s "
            "ORDER BY event_date ASC, COALESCE(event_time, '99:99') ASC, id ASC",
            (start, end),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM calendar_events ORDER BY event_date ASC, COALESCE(event_time, '99:99') ASC, id ASC"
        ).fetchall()
    return jsonify({"events": [_cal_event_json(r) for r in rows]})


@app.route("/calendrier/api/ajouter", methods=["POST"])
def calendrier_api_add():
    data = request.get_json(silent=True) or request.form
    title = (data.get("title") or "").strip()
    event_date = (data.get("event_date") or "").strip()
    event_time = (data.get("event_time") or "").strip()
    description = (data.get("description") or "").strip()
    if not title or not event_date:
        return jsonify({"error": "Merci d'indiquer au moins un titre et une date."}), 400
    db = get_db()
    row = db.execute(
        """INSERT INTO calendar_events (title, description, event_date, event_time, created_by, created_at)
           VALUES (%s, %s, %s, %s, %s, %s) RETURNING *""",
        (title, description or None, event_date, event_time or None,
         session.get("user_email", ""), datetime.utcnow().isoformat()),
    ).fetchone()
    db.commit()
    return jsonify({"event": _cal_event_json(row)})


@app.route("/calendrier/api/<int:event_id>/modifier", methods=["POST"])
def calendrier_api_edit(event_id):
    db = get_db()
    row = db.execute("SELECT * FROM calendar_events WHERE id = %s", (event_id,)).fetchone()
    if not row:
        return jsonify({"error": "Introuvable."}), 404
    if not _cal_can_edit(row):
        return jsonify({"error": "Tu ne peux modifier que tes propres événements (ou demande à l'admin)."}), 403
    data = request.get_json(silent=True) or request.form
    title = (data.get("title") or "").strip()
    event_date = (data.get("event_date") or "").strip()
    event_time = (data.get("event_time") or "").strip()
    description = (data.get("description") or "").strip()
    if not title or not event_date:
        return jsonify({"error": "Merci d'indiquer au moins un titre et une date."}), 400
    updated = db.execute(
        """UPDATE calendar_events SET title = %s, description = %s, event_date = %s, event_time = %s
           WHERE id = %s RETURNING *""",
        (title, description or None, event_date, event_time or None, event_id),
    ).fetchone()
    db.commit()
    return jsonify({"event": _cal_event_json(updated)})


@app.route("/calendrier/api/<int:event_id>/supprimer", methods=["POST"])
def calendrier_api_delete(event_id):
    db = get_db()
    row = db.execute("SELECT * FROM calendar_events WHERE id = %s", (event_id,)).fetchone()
    if not row:
        return jsonify({"error": "Introuvable."}), 404
    if not _cal_can_edit(row):
        return jsonify({"error": "Tu ne peux supprimer que tes propres événements (ou demande à l'admin)."}), 403
    db.execute("DELETE FROM calendar_events WHERE id = %s", (event_id,))
    db.commit()
    return jsonify({"ok": True})

# ---------------------------------------------------------------------------
# CAHIER DES CHARGES — suivi de tâches/exigences du staff, en 3 colonnes
# (à faire / en cours / fait). Tout le staff peut créer une tâche et déplacer
# n'importe quelle tâche d'une colonne à l'autre (travail collaboratif) ; seule
# la personne qui l'a créée (ou l'admin) peut la supprimer. Invisible en démo.
# ---------------------------------------------------------------------------
CHARGES_STATUSES = ["a_faire", "en_cours", "fait"]
CHARGES_STATUS_LABELS = {"a_faire": "À faire", "en_cours": "En cours", "fait": "Fait"}

# ---------------------------------------------------------------------------
# P.P.I.D — reprise numérique, plus lisible et visuelle, du cahier d'entraînement
# individuel papier du club (profil par poste / évaluation rugby / évaluation
# physique), intégrée dans l'onglet de chaque joueur au Cahier des charges.
# ---------------------------------------------------------------------------
PPID_POSITIONS = ["Pilier", "Talon", "2L", "3LC", "3LA", "9", "10", "12-13", "11-14", "15"]

# Clés techniques des critères d'évaluation rugby (stockage en base, stables dans le temps) :
# les 8 premières sont les 8 lignes numérotées de la grille « Critères auto-évaluation par
# poste » (PPID_PROFIL_PAR_POSTE, même ordre), puis Dureté et État d'esprit, communs à tous
# les postes. Les LIBELLÉS affichés dépendent du poste : voir _ppid_rugby_categories_for_position().
PPID_RUGBY_SLOT_KEYS = [
    "melee_fermee", "technique_touche", "plaquer_contest", "soutenir_rucker", "duel_off",
    "habilite_technique", "se_deplacer", "comprehension_systeme",
]
PPID_RUGBY_COMMON_CATEGORIES = [("durete", "Dureté"), ("etat_esprit", "État d'esprit")]
PPID_RUGBY_CATEGORY_KEYS = PPID_RUGBY_SLOT_KEYS + [k for k, _l in PPID_RUGBY_COMMON_CATEGORIES]
# Notes conservées des anciennes grilles, affichées en fin de tableau (« ancienne grille »)
# sans être modifiables : l'ancien critère commun, et les cases de la grille d'avant
# octobre 2026 qui n'existent plus pour le poste (voir _ppid_migrer_grille_2026).
PPID_AFFICHER_ANCIENNE_GRILLE = False  # True : réaffiche les lignes « ancienne grille »
PPID_RUGBY_LEGACY_LABELS = {"durete_etat_esprit": "Dureté / État d'esprit"}
# Marqueur posé dans les notes (clé « _grille ») de toute évaluation faite ou remise à la
# grille d'octobre 2026 : la reprise des anciennes évaluations ne la retouche jamais.
PPID_GRILLE_VERSION = "2026"
PPID_RUGBY_NOTES = ["PAS BON", "MOY", "BIEN", "EXL"]

PPID_PHYSICAL_CATEGORIES = [
    ("capacite_entrainer", "Capacité à s'entraîner / Rustisité"),
    ("poids_composition", "Poids / Composition corporelle"),
    ("force", "Force"),
    ("puissance", "Puissance"),
    ("vitesse", "Vitesse"),
    ("conditionning", "Conditionning / Énergétique"),
]
PPID_PHYSICAL_NOTES = ["Pas bon", "Moyen", "Bien", "Excellent"]
# Rang numérique des notes des 2 échelles (rugby ET physique), pour calculer les flèches de
# progression d'un critère entre 2 évaluations successives — voir _ppid_compute_trends().
PPID_NOTE_RANK = {
    "PAS BON": 1, "MOY": 2, "BIEN": 3, "EXL": 4,
    "Pas bon": 1, "Moyen": 2, "Bien": 3, "Excellent": 4,
}

PPID_ENTRETIEN_TYPES = ["Briefing", "Retour de match", "Préparation de match", "Entretien individuel", "Autre"]

# Grille « Critères auto-évaluation par poste » du club (version d'octobre 2026, envoyée
# par Téo) : 8 critères numérotés par poste. Seule la colonne du poste PPID du joueur
# sélectionné est mise en évidence (voir cahier_charges.html). Dureté et État d'esprit
# s'ajoutent pour tous les postes (PPID_RUGBY_COMMON_CATEGORIES).
PPID_PROFIL_PAR_POSTE = {
    "1": {
        "Pilier": "Mêlée fermée", "Talon": "Lancer", "2L": "Sauter / lifter / touche / CE et CR",
        "3LC": "Duel off / franchissement", "3LA": "Soutenir / rucker", "9": "Transmission",
        "10": "Lecture", "12-13": "Lecture off", "11-14": "Duel / franchissement",
        "15": "Gestion du 3ème rideau / CA",
    },
    "2": {
        "Pilier": "Technique de lift sur touche, coup d'envoi et coup de renvoi",
        "Talon": "Mêlée fermée", "2L": "Mêlée fermée", "3LC": "Assure la continuité",
        "3LA": "Plaquer / contest / défendre", "9": "Colle au ballon", "10": "Stratégie",
        "12-13": "Duel off / franchissement", "11-14": "Gestion des contre-attaques",
        "15": "Compréhension système",
    },
    "3": {
        "Pilier": "Plaquer / contest", "Talon": "Plaquer / contest",
        "2L": "Plaquer / contest / défendre", "3LC": "Contest / plaquer",
        "3LA": "Gagner les contacts / jouer les duels / franchir",
        "9": "Plaquage / circulation défensive", "10": "Plaquage / circulation défensive",
        "12-13": "Circulation déf. / plaquer / contest / défendre", "11-14": "Lecture défense",
        "15": "1 contre 1 déf.",
    },
    "4": {
        "Pilier": "Soutenir / rucker", "Talon": "Soutenir / rucker", "2L": "Soutenir / rucker",
        "3LC": "Soutenir / rucker", "3LA": "Sauter / lifter / lecture touche", "9": "Stratégie",
        "10": "Transmission", "12-13": "Habileté technique (main / pied)",
        "11-14": "Réception / duel aérien", "15": "Jeu au pied",
    },
    "5": {
        "Pilier": "Duel off", "Talon": "Duel off", "2L": "Défense de maul",
        "3LC": "Sauter / lifter / lecture touche", "3LA": "Assure la continuité", "9": "Duel off",
        "10": "Duel / franchissement", "12-13": "Soutenir / ruck offensif",
        "11-14": "Soutenir / ruck offensif", "15": "Duel / franchissement",
    },
    "6": {
        "Pilier": "Habileté technique", "Talon": "Habileté technique",
        "2L": "Duel off / porteur de balle", "3LC": "Plaquer / contest / défendre",
        "3LA": "Habileté technique", "9": "Jeu au pied / sortie de camp et pression",
        "10": "Jeu au pied (pression / occupation / CE / CR / drop)", "12-13": "Communication",
        "11-14": "Habileté technique (mains / pied)", "15": "Habileté technique",
    },
    "7": {
        "Pilier": "Se déplacer / enchaîner les actions",
        "Talon": "Se déplacer / enchaîner les tâches", "2L": "Se déplacer / enchaîner les tâches",
        "3LC": "Habileté technique", "3LA": "Se déplacer / enchaîner les tâches",
        "9": "Leadership", "10": "Gestion contre-attaque",
        "12-13": "Se déplacer / enchaîner les tâches",
        "11-14": "Se déplacer / enchaîner les tâches", "15": "Réception / duel aérien",
    },
    "8": {
        "Pilier": "Compréhension système", "Talon": "Compréhension système",
        "2L": "Compréhension système", "3LC": "Se déplacer / enchaîner les tâches",
        "3LA": "Compréhension système", "9": "Soutenir / rucker",
        "10": "Se déplacer / enchaîner les tâches", "12-13": "Compréhension système",
        "11-14": "Compréhension système", "15": "Se déplacer / enchaîner les actions",
    },
}
PPID_PROFIL_ROWS = list(PPID_PROFIL_PAR_POSTE.keys())


# Passage à la grille d'octobre 2026 (_ppid_migrer_grille_2026) : pour chaque poste, la
# case de l'ancienne grille -> la case de la nouvelle qui porte le même critère (None = le
# critère n'existe plus pour ce poste : la note est gardée en « ancienne grille », avec son
# libellé d'origine). Une case absente de la liste reste à sa place.
PPID_GRILLE_2026_DEPLACEMENTS = {
    "Pilier": {},
    "Talon": {
        "duel_off": None,
        "habilite_technique": "duel_off"
    },
    "2L": {
        "soutenir_rucker": "duel_off",
        "duel_off": None,
        "se_deplacer": None
    },
    "3LC": {
        "melee_fermee": None,
        "plaquer_contest": None,
        "soutenir_rucker": "duel_off",
        "duel_off": None,
        "habilite_technique": "se_deplacer",
        "se_deplacer": "comprehension_systeme",
        "comprehension_systeme": None
    },
    "3LA": {
        "plaquer_contest": None,
        "soutenir_rucker": "duel_off",
        "duel_off": None,
        "habilite_technique": "se_deplacer",
        "se_deplacer": None
    },
    "9": {
        "duel_off": "habilite_technique",
        "habilite_technique": None,
        "se_deplacer": None
    },
    "10": {
        "plaquer_contest": None,
        "duel_off": "habilite_technique",
        "habilite_technique": "se_deplacer",
        "se_deplacer": "comprehension_systeme",
        "comprehension_systeme": None
    },
    "12-13": {
        "plaquer_contest": None,
        "duel_off": "habilite_technique",
        "habilite_technique": "se_deplacer",
        "se_deplacer": "comprehension_systeme",
        "comprehension_systeme": None
    },
    "11-14": {
        "plaquer_contest": None,
        "soutenir_rucker": None,
        "se_deplacer": "comprehension_systeme",
        "comprehension_systeme": None
    },
    "15": {
        "plaquer_contest": "duel_off",
        "soutenir_rucker": None,
        "duel_off": "habilite_technique",
        "habilite_technique": "se_deplacer",
        "se_deplacer": "comprehension_systeme",
        "comprehension_systeme": None
    }
}
PPID_GRILLE_2025_LIBELLES_ARCHIVES = {
    "Pilier": {},
    "Talon": {
        "duel_off": "Défense de maul"
    },
    "2L": {
        "duel_off": "Sauter / lifter / lecture touche",
        "se_deplacer": "Habileté technique"
    },
    "3LC": {
        "melee_fermee": "Mêlée : gestion du ballon",
        "plaquer_contest": "Gagner les contacts / jouer les duels / franchir",
        "duel_off": "Assure la continuité",
        "comprehension_systeme": "Se déplacer / enchaîner les tâches"
    },
    "3LA": {
        "plaquer_contest": "Plaquage / circulation défensive",
        "duel_off": "Duel off",
        "se_deplacer": "Leadership"
    },
    "9": {
        "habilite_technique": "Habileté technique",
        "se_deplacer": "Gestion contre-attaque"
    },
    "10": {
        "plaquer_contest": "Lecture défense",
        "comprehension_systeme": "Se déplacer / enchaîner les tâches"
    },
    "12-13": {
        "plaquer_contest": "1 contre 1 déf.",
        "comprehension_systeme": "Compréhension système"
    },
    "11-14": {
        "plaquer_contest": "Plaquer / contest",
        "soutenir_rucker": "Soutenir / ruck aérien",
        "comprehension_systeme": "Compréhension système"
    },
    "15": {
        "soutenir_rucker": "Duel / franchissement",
        "comprehension_systeme": "Se déplacer / enchaîner les actions"
    }
}


def _ppid_ratings_grille_2026(ratings, position):
    """Réécrit les notes d'une évaluation faite avec l'ancienne grille selon la nouvelle :
    notes déplacées vers la case du même critère, critères disparus archivés sous
    « ancien__<clé> » avec leur libellé. Sans poste connu : rien ne bouge.
    Renvoie (notes, renommages {ancienne clé: nouvelle clé}) — les renommages servent à
    déplacer aussi la couleur choisie pour le commentaire (colonne couleurs)."""
    if not isinstance(ratings, dict) or ratings.get("_grille"):
        return ratings, {}  # déjà à la nouvelle grille (marqueur posé ici et à chaque saisie)
    moves = PPID_GRILLE_2026_DEPLACEMENTS.get(position) or {}
    out = {k: v for k, v in ratings.items() if k not in PPID_RUGBY_SLOT_KEYS}
    out["_grille"] = PPID_GRILLE_VERSION
    renames = {}
    for key in PPID_RUGBY_SLOT_KEYS:
        entry = ratings.get(key)
        if not entry:
            continue
        target = moves.get(key, key)
        if target is None or target in out:
            target = "ancien__" + key
            entry = {**entry, "label": PPID_GRILLE_2025_LIBELLES_ARCHIVES.get(position, {}).get(key, key)}
        out[target] = entry
        if target != key:
            renames[key] = target
    return out, renames


def _ppid_migrer_grille_2026(db):
    """Une seule fois (table app_migrations) : remet les points d'étape rugby déjà saisis
    en face des bons critères de la nouvelle grille, d'après le poste PPID du joueur."""
    db.execute("CREATE TABLE IF NOT EXISTS app_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    if db.execute("SELECT 1 FROM app_migrations WHERE name = %s", ("grille_criteres_2026",)).fetchone():
        return
    rows = db.execute(
        """SELECT e.id, e.ratings, e.couleurs, p.ppid_position FROM ppid_rugby_evals e
           JOIN players p ON p.id = e.player_id"""
    ).fetchall()
    for r in rows:
        try:
            ratings = json.loads(r["ratings"] or "{}")
        except (TypeError, ValueError):
            continue
        new, renames = _ppid_ratings_grille_2026(ratings, r["ppid_position"])
        if new == ratings:
            continue
        couleurs = _text_colors_view(r["couleurs"])
        if renames and couleurs:
            couleurs = {("commentaire__" + renames[k[13:]] if k.startswith("commentaire__") and k[13:] in renames else k): v
                        for k, v in couleurs.items()}
        db.execute("UPDATE ppid_rugby_evals SET ratings = %s, couleurs = %s WHERE id = %s",
                   (json.dumps(new, ensure_ascii=False),
                    json.dumps(couleurs, ensure_ascii=False) if couleurs else None, r["id"]))
    db.execute("INSERT INTO app_migrations (name, applied_at) VALUES (%s, %s)",
               ("grille_criteres_2026", datetime.utcnow().isoformat()))


def _migrer_talonneur_pourcentages(db):
    """Une seule fois par poste (table app_migrations) : quand des critères sont retirés du barème d'un poste,
    on efface leurs réglages enregistrés (sinon ils reviendraient dans la note)."""
    db.execute("CREATE TABLE IF NOT EXISTS app_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    for nom, poste, criteres in (
        ("talonneur_pourcentages_2026_10", "Talonneur",
         ("lanceur", "plaquage", "recup", "soutien", "contact", "contact_dom", "offload", "offload_pct", "passes")),
        ("deuxieme_ligne_facteur_x_2026_10", "2ème ligne",
         ("contact_dom", "contact", "offload", "offload_pct", "passes")),
    ) + tuple(
        ("sans_volumes_2026_10_" + p, p, c) for p, c in (
            ("Pilier", ("lifteur", "plaquage", "ruck", "contact", "activite", "offload", "passes")),
            ("Talonneur", ()), ("2ème ligne", ("sauteur", "lifteur", "plaquage", "contact", "offload", "passes")),
            ("3ème ligne", ("contact", "contact_dom", "plaquage", "plaquage_dom", "offload", "offload_pct", "passes", "sauteur", "lifteur")),
            ("9", ("passes", "passes_pct", "soutien", "plaquage", "plaquage_dom", "recup", "kicks_pct", "contact", "contact_dom", "offload")),
            ("10", ("passes", "plaquage", "offload", "soutien", "plaquage_dom", "recup", "contact_dom", "offload_pct", "break", "def_battu")),
            ("12-13", ("contact", "plaquage", "offload", "passes", "contact_dom", "plaquage_dom")),
            ("11-14", ("plaquage", "offload", "passes")),
            ("15", ("plaquage", "offload", "passes")))) + (
        ("plaquage_pondere_volume_2026_10", "3ème ligne", ("plaquage_pct",)),
        ("recup_en_bonus_2ligne", "2ème ligne", ("recup",)), ("recup_en_bonus_3ligne", "3ème ligne", ("recup",)),
        ("recup_en_bonus_centre", "12-13", ("recup",)), ("recup_en_bonus_ailiers", "11-14", ("recup",)),
        ("recup_en_bonus_pilier", "Pilier", ("recup",)),
        # 27 oct. 2026 (revue des notes avec les coachs) : critères déplacés ou repondérés.
        ("revue_2026_10_27_9", "9", ("ruck_util", "offload_pct", "break")),
        ("revue_2026_10_27_talonneur", "Talonneur", ("x:contact_dom",)),
        ("revue_2026_10_27_ailiers", "11-14", ("x:pdb", "pdb")),
        ("revue_2026_10_27_arriere", "15", ("x:pdb", "pdb")),
    ):
        if db.execute("SELECT 1 FROM app_migrations WHERE name = %s", (nom,)).fetchone():
            continue
        for crit in criteres:
            db.execute("DELETE FROM bareme_reglages WHERE poste = %s AND critere = %s", (poste, crit))
        db.execute("INSERT INTO app_migrations (name, applied_at) VALUES (%s, %s)", (nom, datetime.utcnow().isoformat()))


def _ppid_rugby_categories_for_position(position):
    """Personnalise les libellés des 9 critères d'évaluation rugby selon le poste PPID du
    joueur : au lieu d'imposer les mêmes 9 intitulés génériques à tout le monde (illisible
    quand on doit remplir 59 fiches), chaque poste voit directement SES critères, repris de
    sa colonne dans le tableau de référence « Profil par poste » (ex. un 9 voit « Transmission »
    là où un Pilier voit « Mêlée fermée » — même case techniquement, sens différent pour son
    poste). Sans poste PPID réglé pour ce joueur, on retombe sur les intitulés génériques
    (les lignes du tableau de référence) plutôt que de deviner."""
    categories = []
    for key, row_label in zip(PPID_RUGBY_SLOT_KEYS, PPID_PROFIL_ROWS):
        if position and position in PPID_POSITIONS:
            label = PPID_PROFIL_PAR_POSTE[row_label].get(position) or f"Critère {row_label}"
        else:
            label = f"Critère {row_label}"
        categories.append((key, label))
    categories.extend(PPID_RUGBY_COMMON_CATEGORIES)
    return categories


def _ppid_rugby_legacy_rows(evals):
    """Lignes « ancienne grille » à afficher sous les critères actuels : toute note gardée
    sous une clé qui n'est plus un critère en cours (ancien critère commun « Dureté / État
    d'esprit », cases archivées lors du passage à la nouvelle grille). Libellé : celui
    enregistré avec la note, sinon PPID_RUGBY_LEGACY_LABELS.
    Masqué à la demande de Téo : les anciens critères n'apparaissent plus sur la fiche
    (les notes restent en base, rien n'est effacé)."""
    if not PPID_AFFICHER_ANCIENNE_GRILLE:
        return []
    rows, seen = [], set()
    for ev in evals:
        for key, entry in (ev.get("ratings") or {}).items():
            if key in PPID_RUGBY_CATEGORY_KEYS or key in seen or not isinstance(entry, dict) or not entry:
                continue
            seen.add(key)
            rows.append((key, entry.get("label") or PPID_RUGBY_LEGACY_LABELS.get(key) or key))
    return rows


def _ppid_ratings_view(raw, category_keys):
    """Décode le JSON de notes stocké en texte, en garantissant une entrée pour chaque
    catégorie connue (au cas où de nouvelles catégories seraient ajoutées après coup)."""
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    view = {key: data.get(key) or {} for key in category_keys}
    # Notes d'anciennes grilles (clés qui ne sont plus des critères) : conservées telles
    # quelles pour l'affichage « ancienne grille » et pour ne jamais les perdre à l'édition.
    for key, entry in data.items():
        if key not in view and isinstance(entry, dict) and entry:
            view[key] = entry
    return view

PPID_MONTHS_FR_FULL = [
    "janvier", "février", "mars", "avril", "mai", "juin",
    "juillet", "août", "septembre", "octobre", "novembre", "décembre",
]


def _ppid_date_human(date_str):
    """Formate une date ISO ('2026-08-15') en date lisible en français ('15 août 2026') —
    demande du manager pour que les dates des suivis PPID soient claires d'un coup d'œil sur
    les cartes, plutôt que le format ISO brut (peu lisible, ambigu jour/mois pour un lecteur
    non technique). Retourne la valeur d'origine telle quelle si elle ne ressemble pas à une
    date ISO complète, pour ne jamais planter ni afficher n'importe quoi sur une donnée
    inattendue."""
    if not date_str or len(date_str) < 10:
        return date_str
    try:
        year, month, day = int(date_str[0:4]), int(date_str[5:7]), int(date_str[8:10])
    except ValueError:
        return date_str
    if not (1 <= month <= 12):
        return date_str
    return f"{day} {PPID_MONTHS_FR_FULL[month - 1]} {year}"


def _ppid_rugby_row_view(row):
    r = dict(row)
    r["ratings"] = _ppid_ratings_view(r.get("ratings"), PPID_RUGBY_CATEGORY_KEYS)
    r["couleurs"] = _text_colors_view(r.get("couleurs"))
    r["date_human"] = _ppid_date_human(r.get("eval_date") or (r.get("created_at") or "")[:10])
    return r


def _ppid_physical_row_view(row):
    r = dict(row)
    r["ratings"] = _ppid_ratings_view(r.get("ratings"), [key for key, _label in PPID_PHYSICAL_CATEGORIES])
    r["couleurs"] = _text_colors_view(r.get("couleurs"))
    r["date_human"] = _ppid_date_human(r.get("eval_date") or (r.get("created_at") or "")[:10])
    return r


def _ppid_entretien_row_view(row):
    r = dict(row)
    r["couleurs"] = _text_colors_view(r.get("couleurs"))
    r["date_human"] = _ppid_date_human(r.get("entretien_date") or (r.get("created_at") or "")[:10])
    return r


def _ppid_compute_trends(evals, category_keys, value_getter):
    """La « flèche du temps » demandée par le manager : pour chaque évaluation d'une série
    (rugby OU physique, pour un même joueur), calcule la tendance de chaque critère par
    rapport à l'évaluation précédente de LA MÊME série — on ne lit plus chaque évaluation
    isolément, la progression du joueur dans la durée saute aux yeux. Écrit le résultat dans
    eval['trends'][key] = 'up' | 'down' | 'flat' | None (None = pas de valeur précédente
    comparable, typiquement la toute première évaluation du joueur sur ce critère). Modifie
    les dicts en place : rugby_evals/physical_evals sont ensuite réutilisés tels quels par
    _ppid_timeline, donc les tendances y sont automatiquement disponibles aussi."""
    chronological = sorted(evals, key=lambda e: e.get("eval_date") or (e.get("created_at") or ""))
    last_rank = {}
    for ev in chronological:
        trends = {}
        for key in category_keys:
            rank = PPID_NOTE_RANK.get(value_getter(ev["ratings"].get(key) or {}))
            prev = last_rank.get(key)
            if rank is not None and prev is not None:
                trends[key] = "up" if rank > prev else ("down" if rank < prev else "flat")
            else:
                trends[key] = None
            if rank is not None:
                last_rank[key] = rank
        ev["trends"] = trends

PPID_MONTHS_FR_ABBR = [
    "Janv.", "Févr.", "Mars", "Avr.", "Mai", "Juin",
    "Juil.", "Août", "Sept.", "Oct.", "Nov.", "Déc.",
]


def _ppid_month_label(date_str):
    """Convertit une date ISO ('2026-08-15' ou '2026-08-15T10:00:00') en repère de mois
    court pour l'axe temporel ('Août 26') — retourne None si la date est absente/invalide
    (l'axe n'affiche alors pas de repère pour cette entrée plutôt que de deviner)."""
    if not date_str or len(date_str) < 7:
        return None
    try:
        year, month = int(date_str[0:4]), int(date_str[5:7])
    except ValueError:
        return None
    if not (1 <= month <= 12):
        return None
    return f"{PPID_MONTHS_FR_ABBR[month - 1]} {year % 100:02d}"


def _ppid_timeline(rugby_evals, physical_evals, entretiens):
    """Fusionne les 3 flux du P.P.I.D (évaluation rugby, évaluation physique, cahier
    d'entretien) en une seule chronologie triée par date décroissante — pour voir d'un
    coup tout ce qui concerne un joueur plutôt que de parcourir 3 sections séparées.
    Chaque entrée porte aussi son repère de mois ('month_label', ex. 'Août 26') pour l'axe
    temporel gradué par mois demandé par le manager. On calcule le repère sur CHAQUE entrée
    (pas seulement la première du mois) : c'est le JS côté template qui décide, au moment de
    l'affichage, sur quelle carte le faire apparaître — nécessaire pour que le regroupement
    par mois reste correct même quand les filtres par type masquent certaines entrées."""
    items = []
    for ev in rugby_evals:
        items.append({"type": "rugby", "sort_key": ev.get("eval_date") or (ev.get("created_at") or ""), "data": ev})
    for ev in physical_evals:
        items.append({"type": "physical", "sort_key": ev.get("eval_date") or (ev.get("created_at") or ""), "data": ev})
    for e in entretiens:
        items.append({"type": "entretien", "sort_key": e.get("entretien_date") or (e.get("created_at") or ""), "data": e})
    items.sort(key=lambda it: it["sort_key"] or "", reverse=True)
    for it in items:
        it["month_label"] = _ppid_month_label(it["sort_key"])
    return items


def _staff_display_names_map(db):
    """Email -> prénom, pour afficher qui a fait chaque modif dans le cahier d'entraînement
    (voir 'by' dans les ratings ci-dessous). Couvre l'admin et les comptes staff enregistrés
    en base ; un email qui n'a pas de prénom déclaré (ex. ancien compte STAFF_EMAIL /
    STAFF_PASSWORD par variables d'environnement) retombe sur la partie avant l'arobase,
    gérée côté template plutôt qu'ici."""
    names = {ADMIN_EMAIL.lower(): "Admin"}
    for row in db.execute("SELECT email, first_name FROM staff_accounts").fetchall():
        names[row["email"].lower()] = row["first_name"]
    return names


def _ppid_rugby_ratings_from_form(form, existing_raw, by_email):
    """'by' = dernière personne à avoir changé la note OU le commentaire d'un critère
    (affiché dans le cahier d'entraînement) : mis à jour seulement quand la valeur change
    réellement par rapport à existing_raw, sinon on garde l'auteur précédent — sans quoi
    rouvrir puis renregistrer un point d'étape sans rien changer réattribuerait la note à
    la dernière personne connectée."""
    existing = _ppid_ratings_view(existing_raw, PPID_RUGBY_CATEGORY_KEYS)
    ratings = {}
    for key in PPID_RUGBY_CATEGORY_KEYS:
        note = (form.get(f"note__{key}") or "").strip() or None
        commentaire = (form.get(f"commentaire__{key}") or "").strip() or None
        if note or commentaire:
            prev = existing.get(key) or {}
            entry = {"note": note, "commentaire": commentaire}
            if note != prev.get("note") or commentaire != prev.get("commentaire"):
                entry["by"] = by_email
            elif prev.get("by"):
                entry["by"] = prev.get("by")
            ratings[key] = entry
    for key, entry in existing.items():
        if key not in PPID_RUGBY_CATEGORY_KEYS and entry:
            ratings[key] = entry  # ancienne grille : jamais effacée par une modification
    ratings["_grille"] = PPID_GRILLE_VERSION
    return json.dumps(ratings, ensure_ascii=False)


def _ppid_physical_coach_ratings_from_form(form, existing_raw, by_email):
    """Fusionne les notes 'coach' saisies par le staff avec les 'auto' déjà présentes
    (remplies par le joueur) : le formulaire staff ne doit jamais écraser l'auto-évaluation
    du joueur, et inversement (voir ppid_physical_auto_update). 'by' suit la même logique
    que côté rugby, mais uniquement sur le champ 'coach' (le seul renseigné depuis cette
    page) : mis à jour seulement quand sa valeur change vraiment."""
    existing = _ppid_ratings_view(existing_raw, [key for key, _label in PPID_PHYSICAL_CATEGORIES])
    ratings = {}
    for key, _label in PPID_PHYSICAL_CATEGORIES:
        coach = (form.get(f"coach__{key}") or "").strip()
        prev = existing.get(key) or {}
        entry = dict(prev)
        if coach:
            if coach != prev.get("coach"):
                entry["by"] = by_email
            entry["coach"] = coach
        elif "coach" in entry:
            del entry["coach"]
            entry.pop("by", None)
        if entry:
            ratings[key] = entry
    return json.dumps(ratings, ensure_ascii=False)


def _ppid_physical_auto_ratings_from_form(form, existing_raw):
    existing = _ppid_ratings_view(existing_raw, [key for key, _label in PPID_PHYSICAL_CATEGORIES])
    ratings = {}
    for key, _label in PPID_PHYSICAL_CATEGORIES:
        auto = (form.get(f"auto__{key}") or "").strip()
        entry = dict(existing.get(key) or {})
        if auto:
            entry["auto"] = auto
        elif "auto" in entry:
            del entry["auto"]
        if entry:
            ratings[key] = entry
    return json.dumps(ratings, ensure_ascii=False)


@app.route("/cahier-des-charges")
def cahier_charges():
    db = get_db()
    joueur_id = request.args.get("joueur", type=int)
    players = db.execute(
        """SELECT p.*, g.name AS group_name FROM players p
           LEFT JOIN player_groups g ON g.id = p.group_id
           ORDER BY g.name NULLS LAST, p.last_name, p.first_name"""
    ).fetchall()
    # Regroupés par groupe (Avants/Trois-quarts...) pour une navigation plus lisible que
    # 59 joueurs à plat — voir cahier_charges.html (barre de recherche + sections repliables).
    grouped_players = {}
    for p in players:
        grouped_players.setdefault(p["group_name"] or "Sans groupe", []).append(p)
    selected_player = None
    if joueur_id:
        selected_player = db.execute(
            """SELECT p.*, g.name AS group_name FROM players p
               LEFT JOIN player_groups g ON g.id = p.group_id
               WHERE p.id = %s""",
            (joueur_id,),
        ).fetchone()
        if not selected_player:
            joueur_id = None
    # IS NOT DISTINCT FROM plutôt que '=' : gère nativement le cas joueur_id=None (tâches
    # générales du staff, sans joueur) sans avoir à écrire 2 requêtes différentes.
    rows = db.execute(
        "SELECT * FROM charges_items WHERE player_id IS NOT DISTINCT FROM %s ORDER BY created_at DESC, id DESC",
        (joueur_id,),
    ).fetchall()
    columns = {status: [] for status in CHARGES_STATUSES}
    for r in rows:
        r = dict(r)
        r["can_delete"] = _doc_can_delete(r)
        r["date_human"] = (r["created_at"] or "")[:10]
        r["couleurs"] = _text_colors_view(r.get("couleurs"))
        columns.setdefault(r["status"], []).append(r)
    docs_view = []
    rugby_evals, physical_evals, entretiens = [], [], []
    if selected_player:
        docs = db.execute(
            """SELECT * FROM documents WHERE shared_player_id = %s AND visibility = 'player'
               ORDER BY uploaded_at DESC, id DESC""",
            (joueur_id,),
        ).fetchall()
        for d in docs:
            d = dict(d)
            d["icon"] = _doc_icon(d)
            d["ext"] = _doc_ext(d["filename"])
            d["inline"] = d["kind"] == "file" and d["ext"] in DOC_INLINE_EXTENSIONS
            d["size_human"] = _human_size(d["size_bytes"])
            d["can_delete"] = _doc_can_delete(d)
            d["date_human"] = (d["uploaded_at"] or "")[:10]
            docs_view.append(d)
        rugby_evals = [
            _ppid_rugby_row_view(r) for r in db.execute(
                "SELECT * FROM ppid_rugby_evals WHERE player_id = %s ORDER BY eval_date DESC NULLS LAST, id DESC",
                (joueur_id,),
            ).fetchall()
        ]
        physical_evals = [
            _ppid_physical_row_view(r) for r in db.execute(
                "SELECT * FROM ppid_physical_evals WHERE player_id = %s ORDER BY eval_date DESC NULLS LAST, id DESC",
                (joueur_id,),
            ).fetchall()
        ]
        entretiens = [
            _ppid_entretien_row_view(r) for r in db.execute(
                "SELECT * FROM ppid_entretiens WHERE player_id = %s ORDER BY entretien_date DESC, id DESC",
                (joueur_id,),
            ).fetchall()
        ]
        _ppid_compute_trends(rugby_evals, PPID_RUGBY_CATEGORY_KEYS, lambda r: r.get("note"))
        _ppid_compute_trends(physical_evals, [key for key, _label in PPID_PHYSICAL_CATEGORIES], lambda r: r.get("coach"))
    # Tableaux croisés critères × périodes (demande du manager, format identique à son fichier
    # Excel) : les colonnes vont de la période la plus ancienne à la plus récente (gauche à
    # droite), donc tri croissant — à l'inverse de rugby_evals/physical_evals (tri décroissant,
    # utilisé ailleurs pour le bilan global où on veut le plus récent en premier).
    rugby_evals_asc = sorted(rugby_evals, key=lambda e: e.get("eval_date") or (e.get("created_at") or ""))
    physical_evals_asc = sorted(physical_evals, key=lambda e: e.get("eval_date") or (e.get("created_at") or ""))
    return render_template(
        "cahier_charges.html", stats_sheet=(_player_stats_sheet_context(dict(selected_player)) if selected_player else None),
        columns=columns, statuses=CHARGES_STATUSES,
        status_labels=CHARGES_STATUS_LABELS, total_count=len(rows),
        grouped_players=grouped_players, selected_player=selected_player, joueur_id=joueur_id, docs=docs_view,
        rugby_evals=rugby_evals, physical_evals=physical_evals, entretiens=entretiens,
        rugby_evals_asc=rugby_evals_asc, physical_evals_asc=physical_evals_asc,
        ppid_timeline=_ppid_timeline(rugby_evals, physical_evals, entretiens),
        staff_names=_staff_display_names_map(db),
        ppid_positions=PPID_POSITIONS,
        ppid_rugby_categories=_ppid_rugby_categories_for_position(selected_player.get("ppid_position") if selected_player else None),
        ppid_rugby_legacy=_ppid_rugby_legacy_rows(rugby_evals),
        ppid_rugby_common=PPID_RUGBY_COMMON_CATEGORIES,
        ppid_rugby_notes=PPID_RUGBY_NOTES, ppid_physical_categories=PPID_PHYSICAL_CATEGORIES,
        ppid_physical_notes=PPID_PHYSICAL_NOTES, ppid_profil_rows=PPID_PROFIL_ROWS,
        ppid_profil_par_poste=PPID_PROFIL_PAR_POSTE, ppid_entretien_types=PPID_ENTRETIEN_TYPES,
    )


@app.route("/cahier-des-charges/joueur/ajouter", methods=["POST"])
def cahier_player_add():
    """Bouton « + Joueur » du cahier : un nouveau joueur intègre le CDF en cours de saison.
    Ouvert à l'admin et au staff (pas aux comptes joueurs ni au mode démo). L'email est
    obligatoire : c'est l'identifiant du joueur pour son espace « Mes évaluations »."""
    if not session.get("logged_in") or session.get("is_player") or session.get("demo_forced"):
        abort(403)
    first_name = request.form.get("first_name", "").strip()
    last_name = request.form.get("last_name", "").strip()
    email = request.form.get("email", "").strip().lower()
    poste = request.form.get("ppid_position") or None
    if poste and poste not in PPID_POSITIONS:
        abort(400)
    if not first_name or not last_name or "@" not in email:
        flash("Merci de renseigner le prénom, le nom et un email valide.", "error")
        return redirect(url_for("cahier_charges"))
    db = get_db()
    if db.execute("SELECT 1 FROM players WHERE email = %s", (email,)).fetchone():
        flash("Un joueur avec cet email existe déjà.", "error")
        return redirect(url_for("cahier_charges"))
    if db.execute("SELECT 1 FROM staff_accounts WHERE email = %s", (email,)).fetchone():
        flash("Cet email est déjà celui d'un accès staff.", "error")
        return redirect(url_for("cahier_charges"))
    forwards = {"Pilier", "Talon", "2L", "3LC", "3LA"}
    group_name = ("Avants" if poste in forwards else "Trois-quarts") if poste else None
    group = db.execute("SELECT id FROM player_groups WHERE name = %s", (group_name,)).fetchone() if group_name else None
    row = db.execute(
        """INSERT INTO players (first_name, last_name, email, group_id, ppid_position, created_at)
           VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
        (first_name, last_name, email, group["id"] if group else None, poste, datetime.utcnow().isoformat()),
    ).fetchone()
    db.commit()
    flash(f"{first_name} {last_name} ajouté au cahier d'entraînement.", "success")
    return redirect(url_for("cahier_charges", joueur=row["id"]))


@app.route("/cahier-des-charges/ajouter", methods=["POST"])
def cahier_charges_add():
    title = request.form.get("title", "").strip()
    description = request.form.get("description", "").strip()
    player_id = request.form.get("player_id") or None
    if not title:
        flash("Merci d'indiquer au moins un titre.", "error")
    else:
        db = get_db()
        db.execute(
            """INSERT INTO charges_items (title, description, status, created_by, created_at, player_id, couleurs)
               VALUES (%s, %s, 'a_faire', %s, %s, %s, %s)""",
            (title, description or None, session.get("user_email", ""), datetime.utcnow().isoformat(), player_id,
             _text_colors_from_form(request.form)),
        )
        db.commit()
        flash("Tâche ajoutée.", "success")
    return redirect(url_for("cahier_charges", joueur=player_id))


@app.route("/cahier-des-charges/<int:item_id>/statut", methods=["POST"])
def cahier_charges_status(item_id):
    new_status = request.form.get("status", "")
    if new_status not in CHARGES_STATUSES:
        abort(400)
    db = get_db()
    row = db.execute("SELECT * FROM charges_items WHERE id = %s", (item_id,)).fetchone()
    if not row:
        abort(404)
    db.execute(
        "UPDATE charges_items SET status = %s, updated_at = %s WHERE id = %s",
        (new_status, datetime.utcnow().isoformat(), item_id),
    )
    db.commit()
    flash(f"Tâche déplacée vers « {CHARGES_STATUS_LABELS[new_status]} ».", "success")
    return redirect(url_for("cahier_charges", joueur=row["player_id"]))


@app.route("/cahier-des-charges/<int:item_id>/supprimer", methods=["POST"])
def cahier_charges_delete(item_id):
    db = get_db()
    row = db.execute("SELECT * FROM charges_items WHERE id = %s", (item_id,)).fetchone()
    if not row:
        abort(404)
    player_id = row["player_id"]
    if not _doc_can_delete(dict(row)):
        flash("Tu ne peux supprimer que les tâches que tu as créées (ou demande à l'admin).", "error")
    else:
        db.execute("DELETE FROM charges_items WHERE id = %s", (item_id,))
        db.commit()
        flash("Tâche supprimée.", "success")
    return redirect(url_for("cahier_charges", joueur=player_id))


@app.route("/cahier-des-charges/joueur/<int:player_id>/document", methods=["POST"])
def cahier_charges_upload(player_id):
    db = get_db()
    player = db.execute("SELECT * FROM players WHERE id = %s", (player_id,)).fetchone()
    if not player:
        abort(404)
    files = [f for f in request.files.getlist("files") if f and f.filename]
    if not files:
        flash("Merci de sélectionner au moins un fichier.", "error")
        return redirect(url_for("cahier_charges", joueur=player_id))
    saved = 0
    for file in files:
        payload = file.read()
        if not payload:
            continue
        db.execute(
            """INSERT INTO documents
               (kind, filename, mimetype, size_bytes, data, uploaded_by, uploaded_at,
                visibility, shared_player_id)
               VALUES ('file', %s, %s, %s, %s, %s, %s, 'player', %s)""",
            (
                file.filename, file.mimetype or "application/octet-stream",
                len(payload), psycopg2.Binary(payload),
                session.get("user_email", ""), datetime.utcnow().isoformat(), player_id,
            ),
        )
        saved += 1
    db.commit()
    flash(
        f"{saved} fichier{'s' if saved > 1 else ''} déposé{'s' if saved > 1 else ''} pour "
        f"{player['first_name']} {player['last_name']} — visible par lui dans « Mes documents ».",
        "success",
    )
    return redirect(url_for("cahier_charges", joueur=player_id))


@app.route("/cahier-des-charges/joueur/<int:player_id>/lien", methods=["POST"])
def cahier_charges_add_link(player_id):
    db = get_db()
    player = db.execute("SELECT * FROM players WHERE id = %s", (player_id,)).fetchone()
    if not player:
        abort(404)
    title = request.form.get("title", "").strip()
    url = request.form.get("url", "").strip()
    if not url or not (url.startswith("http://") or url.startswith("https://")):
        flash("Merci de coller un lien complet (commençant par http:// ou https://).", "error")
    else:
        db.execute(
            """INSERT INTO documents (kind, url, title, uploaded_by, uploaded_at, visibility, shared_player_id)
               VALUES ('link', %s, %s, %s, %s, 'player', %s)""",
            (url, title or url, session.get("user_email", ""), datetime.utcnow().isoformat(), player_id),
        )
        db.commit()
        flash(f"Lien ajouté — visible par {player['first_name']} dans « Mes documents ».", "success")
    return redirect(url_for("cahier_charges", joueur=player_id))


@app.route("/cahier-des-charges/document/<int:doc_id>/supprimer", methods=["POST"])
def cahier_charges_doc_delete(doc_id):
    db = get_db()
    doc = db.execute("SELECT * FROM documents WHERE id = %s", (doc_id,)).fetchone()
    if not doc:
        abort(404)
    player_id = doc["shared_player_id"]
    if not _doc_can_delete(dict(doc)):
        flash("Tu ne peux supprimer que tes propres dépôts (ou demande à l'admin).", "error")
    else:
        db.execute("DELETE FROM documents WHERE id = %s", (doc_id,))
        db.commit()
        flash("Document supprimé.", "success")
    return redirect(url_for("cahier_charges", joueur=player_id))


@app.route("/cahier-des-charges/joueur/<int:player_id>/evaluation-rugby/ajouter", methods=["POST"])
def ppid_rugby_add(player_id):
    db = get_db()
    player = db.execute("SELECT * FROM players WHERE id = %s", (player_id,)).fetchone()
    if not player:
        abort(404)
    period_label = request.form.get("period_label", "").strip()
    if not period_label:
        flash("Merci d'indiquer un intitulé de période (ex. « Novembre - Janvier »).", "error")
        return redirect(url_for("cahier_charges", joueur=player_id))
    eval_date = request.form.get("eval_date", "").strip() or None
    ratings = _ppid_rugby_ratings_from_form(request.form, "{}", session.get("user_email", ""))
    objectifs = request.form.get("objectifs", "").strip() or None
    entrainements = request.form.get("entrainements", "").strip() or None
    db.execute(
        """INSERT INTO ppid_rugby_evals
           (player_id, period_label, eval_date, ratings, objectifs, entrainements, created_by, created_at, couleurs)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (player_id, period_label, eval_date, ratings, objectifs, entrainements,
         session.get("user_email", ""), datetime.utcnow().isoformat(), _text_colors_from_form(request.form)),
    )
    db.commit()
    flash(f"Point d'étape rugby ajouté pour {player['first_name']} {player['last_name']}.", "success")
    return redirect(url_for("cahier_charges", joueur=player_id))


@app.route("/cahier-des-charges/evaluation-rugby/<int:eval_id>/modifier", methods=["POST"])
def ppid_rugby_edit(eval_id):
    db = get_db()
    row = db.execute("SELECT * FROM ppid_rugby_evals WHERE id = %s", (eval_id,)).fetchone()
    if not row:
        abort(404)
    period_label = request.form.get("period_label", "").strip() or row["period_label"]
    eval_date = request.form.get("eval_date", "").strip() or None
    ratings = _ppid_rugby_ratings_from_form(request.form, row["ratings"], session.get("user_email", ""))
    objectifs = request.form.get("objectifs", "").strip() or None
    entrainements = request.form.get("entrainements", "").strip() or None
    db.execute(
        """UPDATE ppid_rugby_evals SET period_label = %s, eval_date = %s, ratings = %s,
           objectifs = %s, entrainements = %s, couleurs = %s, updated_at = %s WHERE id = %s""",
        (period_label, eval_date, ratings, objectifs, entrainements, _text_colors_from_form(request.form),
         datetime.utcnow().isoformat(), eval_id),
    )
    db.commit()
    flash("Point d'étape rugby mis à jour.", "success")
    return redirect(url_for("cahier_charges", joueur=row["player_id"]))


@app.route("/cahier-des-charges/evaluation-rugby/<int:eval_id>/supprimer", methods=["POST"])
def ppid_rugby_delete(eval_id):
    db = get_db()
    row = db.execute("SELECT * FROM ppid_rugby_evals WHERE id = %s", (eval_id,)).fetchone()
    if not row:
        abort(404)
    db.execute("DELETE FROM ppid_rugby_evals WHERE id = %s", (eval_id,))
    db.commit()
    flash("Point d'étape rugby supprimé.", "success")
    return redirect(url_for("cahier_charges", joueur=row["player_id"]))


@app.route("/cahier-des-charges/joueur/<int:player_id>/evaluation-physique/ajouter", methods=["POST"])
def ppid_physical_add(player_id):
    db = get_db()
    player = db.execute("SELECT * FROM players WHERE id = %s", (player_id,)).fetchone()
    if not player:
        abort(404)
    period_label = request.form.get("period_label", "").strip()
    if not period_label:
        flash("Merci d'indiquer un intitulé de période (ex. « Novembre - Janvier »).", "error")
        return redirect(url_for("cahier_charges", joueur=player_id))
    eval_date = request.form.get("eval_date", "").strip() or None
    ratings = _ppid_physical_coach_ratings_from_form(request.form, "{}", session.get("user_email", ""))
    commentaires = request.form.get("commentaires", "").strip() or None
    axe_musculation = request.form.get("axe_musculation", "").strip() or None
    axe_terrain = request.form.get("axe_terrain", "").strip() or None
    db.execute(
        """INSERT INTO ppid_physical_evals
           (player_id, period_label, eval_date, ratings, commentaires, axe_musculation, axe_terrain,
            created_by, created_at, couleurs)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (player_id, period_label, eval_date, ratings, commentaires, axe_musculation, axe_terrain,
         session.get("user_email", ""), datetime.utcnow().isoformat(), _text_colors_from_form(request.form)),
    )
    db.commit()
    flash(f"Point d'étape physique ajouté pour {player['first_name']} {player['last_name']}.", "success")
    return redirect(url_for("cahier_charges", joueur=player_id))


@app.route("/cahier-des-charges/evaluation-physique/<int:eval_id>/modifier", methods=["POST"])
def ppid_physical_edit(eval_id):
    db = get_db()
    row = db.execute("SELECT * FROM ppid_physical_evals WHERE id = %s", (eval_id,)).fetchone()
    if not row:
        abort(404)
    period_label = request.form.get("period_label", "").strip() or row["period_label"]
    eval_date = request.form.get("eval_date", "").strip() or None
    ratings = _ppid_physical_coach_ratings_from_form(request.form, row["ratings"], session.get("user_email", ""))
    commentaires = request.form.get("commentaires", "").strip() or None
    axe_musculation = request.form.get("axe_musculation", "").strip() or None
    axe_terrain = request.form.get("axe_terrain", "").strip() or None
    db.execute(
        """UPDATE ppid_physical_evals SET period_label = %s, eval_date = %s, ratings = %s,
           commentaires = %s, axe_musculation = %s, axe_terrain = %s, couleurs = %s, updated_at = %s WHERE id = %s""",
        (period_label, eval_date, ratings, commentaires, axe_musculation, axe_terrain,
         _text_colors_from_form(request.form), datetime.utcnow().isoformat(), eval_id),
    )
    db.commit()
    flash("Point d'étape physique mis à jour.", "success")
    return redirect(url_for("cahier_charges", joueur=row["player_id"]))


@app.route("/cahier-des-charges/evaluation-physique/<int:eval_id>/supprimer", methods=["POST"])
def ppid_physical_delete(eval_id):
    db = get_db()
    row = db.execute("SELECT * FROM ppid_physical_evals WHERE id = %s", (eval_id,)).fetchone()
    if not row:
        abort(404)
    db.execute("DELETE FROM ppid_physical_evals WHERE id = %s", (eval_id,))
    db.commit()
    flash("Point d'étape physique supprimé.", "success")
    return redirect(url_for("cahier_charges", joueur=row["player_id"]))


@app.route("/cahier-des-charges/joueur/<int:player_id>/entretien/ajouter", methods=["POST"])
def ppid_entretien_add(player_id):
    db = get_db()
    player = db.execute("SELECT * FROM players WHERE id = %s", (player_id,)).fetchone()
    if not player:
        abort(404)
    entretien_date = request.form.get("entretien_date", "").strip()
    entretien_type = request.form.get("entretien_type", "").strip()
    notes = request.form.get("notes", "").strip()
    if not entretien_date or entretien_type not in PPID_ENTRETIEN_TYPES:
        flash("Merci d'indiquer une date et un type d'entretien valides.", "error")
        return redirect(url_for("cahier_charges", joueur=player_id))
    db.execute(
        """INSERT INTO ppid_entretiens (player_id, entretien_date, entretien_type, notes, created_by, created_at, couleurs)
           VALUES (%s, %s, %s, %s, %s, %s, %s)""",
        (player_id, entretien_date, entretien_type, notes or None, session.get("user_email", ""),
         datetime.utcnow().isoformat(), _text_colors_from_form(request.form)),
    )
    db.commit()
    flash(f"Entretien ajouté au cahier de {player['first_name']} — visible par lui dans « Mes évaluations ».", "success")
    return redirect(url_for("cahier_charges", joueur=player_id))


@app.route("/cahier-des-charges/entretien/<int:entretien_id>/modifier", methods=["POST"])
def ppid_entretien_edit(entretien_id):
    db = get_db()
    row = db.execute("SELECT * FROM ppid_entretiens WHERE id = %s", (entretien_id,)).fetchone()
    if not row:
        abort(404)
    entretien_date = request.form.get("entretien_date", "").strip() or row["entretien_date"]
    entretien_type = request.form.get("entretien_type", "").strip()
    if entretien_type not in PPID_ENTRETIEN_TYPES:
        entretien_type = row["entretien_type"]
    notes = request.form.get("notes", "").strip()
    db.execute(
        "UPDATE ppid_entretiens SET entretien_date = %s, entretien_type = %s, notes = %s, couleurs = %s, updated_at = %s WHERE id = %s",
        (entretien_date, entretien_type, notes or None, _text_colors_from_form(request.form),
         datetime.utcnow().isoformat(), entretien_id),
    )
    db.commit()
    flash("Entretien mis à jour.", "success")
    return redirect(url_for("cahier_charges", joueur=row["player_id"]))


@app.route("/cahier-des-charges/entretien/<int:entretien_id>/supprimer", methods=["POST"])
def ppid_entretien_delete(entretien_id):
    db = get_db()
    row = db.execute("SELECT * FROM ppid_entretiens WHERE id = %s", (entretien_id,)).fetchone()
    if not row:
        abort(404)
    db.execute("DELETE FROM ppid_entretiens WHERE id = %s", (entretien_id,))
    db.commit()
    flash("Entretien supprimé.", "success")
    return redirect(url_for("cahier_charges", joueur=row["player_id"]))

# ---------------------------------------------------------------------------
# GESTION DES JOUEURS (ADMIN) — effectif (ajout manuel + import Excel), groupes
# personnalisables (Avants/Trois-quarts par défaut, l'admin peut en créer
# d'autres), et actions sur un joueur (changer de groupe, réinitialiser le mot
# de passe, supprimer le compte). Réservé à l'admin (@admin_required) : le
# staff est bien connecté mais ne gère pas les comptes joueurs.
# ---------------------------------------------------------------------------
# Postes de terrain -> catégorie (mêmes 7 catégories que SQUAD_ROSTER dans
# parser.py). Ordre de test volontaire pour lever les ambiguïtés des postes
# polyvalents saisis dans le fichier Excel du club (ex. "Pilier - Talonneur"
# doit ressortir en Talonneur, "Pilier droit / 2ème ligne" doit ressortir en
# Pilier) : on retient la 1ère catégorie qui correspond, dans cet ordre.


def _classify_player_position(poste):
    p = (poste or "").lower()
    if "talonneur" in p:
        return "Talonneur"
    if "mêlée" in p or "melee" in p or "ouverture" in p:
        return "Charnière"
    if "pilier" in p:
        return "Pilier"
    has_l = bool(re.search(r"\bl\b", p)) or "ligne" in p
    if "2" in p and has_l:
        return "2ème ligne"
    if "3" in p and has_l:
        return "3ème ligne"
    if "ailier" in p or "arrière" in p or "arriere" in p:
        return "Ailier/Arrière"
    if "centre" in p:
        return "Centre"
    return None

# Classification plus fine (10 postes du P.P.I.D — voir PPID_POSITIONS) que
# _classify_player_position ci-dessus (7 catégories, seulement pour Avants/Trois-quarts) :
# réutilise le même texte « Poste » du fichier Excel du club pour pré-remplir le poste PPID
# à l'import, plutôt que de faire régler les ~60 joueurs un par un à la main. Peut renvoyer
# None quand le texte ne permet pas de trancher (ex. « 3ème ligne » seul, sans « aile » ni
# « centre », ou « Charnière » seul, sans « mêlée » ni « ouverture ») : le poste reste alors
# à régler manuellement pour ce joueur (voir le message de fin d'import).


def _classify_ppid_position(poste):
    p = (poste or "").lower()
    has_melee = "mêlée" in p or "melee" in p
    has_ouverture = "ouverture" in p
    if has_melee and not has_ouverture:
        return "9"
    if has_ouverture and not has_melee:
        return "10"
    if "talonneur" in p:
        return "Talon"
    if "pilier" in p:
        return "Pilier"
    has_l = bool(re.search(r"\bl\b", p)) or "ligne" in p
    if "2" in p and has_l:
        return "2L"
    if "3" in p and has_l:
        if "centre" in p:
            return "3LC"
        if "aile" in p:
            return "3LA"
        return None
    has_ailier = "ailier" in p or "aile" in p
    has_arriere = "arrière" in p or "arriere" in p
    if has_ailier and not has_arriere:
        return "11-14"
    if has_arriere and not has_ailier:
        return "15"
    if "centre" in p:
        return "12-13"
    return None

# Regroupement par défaut avant/trois-quarts (convention rugby classique), utilisé
# uniquement pour proposer un groupe de partage de documents à l'import — l'admin
# peut ensuite réaffecter n'importe quel joueur à n'importe quel groupe à la main.
_FORWARD_CATEGORIES = {"Pilier", "Talonneur", "2ème ligne", "3ème ligne"}


def _default_group_name_for_category(cat):
    if cat is None:
        return None
    return "Avants" if cat in _FORWARD_CATEGORIES else "Trois-quarts"


def _split_player_name(full_name):
    """Sépare 'NOM Prénom' (format du fichier Excel du club, nom de famille en
    MAJUSCULES en tête) en (prénom, nom). Gère les noms de famille à plusieurs mots
    (ex. 'PERDIGON LE NAOUR Oscar') et les prénoms composés (ex. 'FUKWAMOKO Mauricio
    Lorenzo') : le nom de famille est la suite de mots ENTIÈREMENT EN MAJUSCULES en
    début de chaîne, le reste est le prénom. Si toute la chaîne est en majuscules
    (mauvaise saisie), le dernier mot est pris comme prénom par défaut."""
    tokens = (full_name or "").split()
    if not tokens:
        return "", ""
    idx = 0
    while idx < len(tokens) and tokens[idx].isupper():
        idx += 1
    if idx == 0:
        idx = 1
    if idx >= len(tokens):
        idx = max(1, len(tokens) - 1)
    last = " ".join(tokens[:idx]).title()
    first = " ".join(tokens[idx:])
    return first, last


@app.route("/admin/joueurs")
@admin_required
def admin_joueurs():
    db = get_db()
    groups = db.execute("SELECT * FROM player_groups ORDER BY name").fetchall()
    players = db.execute(
        """SELECT p.*, g.name AS group_name FROM players p
           LEFT JOIN player_groups g ON g.id = p.group_id
           ORDER BY p.last_name, p.first_name"""
    ).fetchall()
    staff_accounts = db.execute(
        "SELECT * FROM staff_accounts ORDER BY last_name, first_name"
    ).fetchall()
    return render_template("admin_joueurs.html", staff_scopes=STAFF_SCOPES, groups=groups, players=players,
                           ppid_positions=PPID_POSITIONS, staff_accounts=staff_accounts)


@app.route("/admin/joueurs/ajouter", methods=["POST"])
@admin_required
def admin_joueurs_ajouter():
    first_name = request.form.get("first_name", "").strip()
    last_name = request.form.get("last_name", "").strip()
    email = request.form.get("email", "").strip().lower()
    group_id = request.form.get("group_id") or None
    if not first_name or not last_name or not email or "@" not in email:
        flash("Merci de renseigner prénom, nom et un email valide.", "error")
        return redirect(url_for("admin_joueurs"))
    db = get_db()
    existing = db.execute("SELECT id FROM players WHERE email = %s", (email,)).fetchone()
    if existing:
        flash("Un joueur avec cet email existe déjà.", "error")
        return redirect(url_for("admin_joueurs"))
    db.execute(
        "INSERT INTO players (first_name, last_name, email, group_id, created_at) VALUES (%s, %s, %s, %s, %s)",
        (first_name, last_name, email, group_id, datetime.utcnow().isoformat()),
    )
    db.commit()
    flash(f"{first_name} {last_name} ajouté. Il pourra se connecter avec {email} et choisira son mot de passe à la 1ère connexion.", "success")
    return redirect(url_for("admin_joueurs"))


@app.route("/admin/joueurs/importer", methods=["POST"])
@admin_required
def admin_joueurs_importer():
    file = request.files.get("fichier")
    if not file or not file.filename:
        flash("Merci de sélectionner un fichier Excel (.xlsx).", "error")
        return redirect(url_for("admin_joueurs"))
    try:
        wb = openpyxl.load_workbook(file, data_only=True)
        ws = wb.worksheets[0]
    except Exception:
        flash("Fichier Excel illisible. Vérifie que c'est bien un fichier .xlsx.", "error")
        return redirect(url_for("admin_joueurs"))
    if request.form.get("synchroniser"):
        # Mode « l'effectif = exactement ce fichier » : rien n'est modifié tout de suite,
        # on affiche d'abord le récapitulatif (ajouts / postes / suppressions) à valider.
        rows, error = _roster_rows_from_sheet(ws)
        if error:
            flash(error, "error")
            return redirect(url_for("admin_joueurs"))
        return _render_roster_sync_preview(rows)
    # Repère la ligne d'en-têtes (contient "Mail" ou "Email") pour situer les colonnes
    # NOM Prénom / Poste / Mail, plutôt que de figer des numéros de colonnes qui
    # casseraient si le fichier du club change légèrement de mise en page.
    header_row, col_nom, col_poste, col_mail = None, None, None, None
    for r in range(1, min(ws.max_row, 10) + 1):
        row_vals = [ws.cell(row=r, column=c).value for c in range(1, ws.max_column + 1)]
        for c, v in enumerate(row_vals, start=1):
            if not isinstance(v, str):
                continue
            low = v.strip().lower()
            if "mail" in low:
                col_mail = c
            elif "poste" in low:
                col_poste = c
            elif "nom" in low and col_nom is None:
                col_nom = c
        if col_mail:
            header_row = r
            break
    if not header_row or not col_nom or not col_mail:
        flash("Colonnes attendues introuvables (il faut au moins une colonne « NOM Prénom » et une colonne « Mail »).", "error")
        return redirect(url_for("admin_joueurs"))
    db = get_db()
    groups = {g["name"]: g["id"] for g in db.execute("SELECT id, name FROM player_groups").fetchall()}
    created, updated, uncategorized, ppid_unresolved = 0, 0, [], []
    for r in range(header_row + 1, ws.max_row + 1):
        nom_prenom = ws.cell(row=r, column=col_nom).value
        mail = ws.cell(row=r, column=col_mail).value
        poste = ws.cell(row=r, column=col_poste).value if col_poste else None
        if not nom_prenom or not mail or "@" not in str(mail):
            continue
        email = str(mail).strip().lower()
        first, last = _split_player_name(str(nom_prenom).strip())
        if not last:
            continue
        cat = _classify_player_position(str(poste or ""))
        if cat is None:
            uncategorized.append(f"{first} {last}".strip())
        group_name = _default_group_name_for_category(cat)
        group_id = groups.get(group_name) if group_name else None
        # Poste PPID (plus fin que le groupe Avants/Trois-quarts) déduit du même texte
        # « Poste » du fichier Excel — voir _classify_ppid_position. Repéré séparément de
        # `cat` ci-dessus : un joueur peut être correctement classé Avant/Trois-quarts
        # (cat non None) tout en restant ambigu pour le poste PPID précis (ex. « 3ème
        # ligne » sans préciser aile/centre), et inversement.
        ppid_pos = _classify_ppid_position(str(poste or ""))
        if ppid_pos is None:
            ppid_unresolved.append(f"{first} {last}".strip())
        existing = db.execute("SELECT id, group_id FROM players WHERE email = %s", (email,)).fetchone()
        if existing:
            # COALESCE(ppid_position, ...) : ne remplit que si le poste n'a encore jamais
            # été réglé, pour ne jamais écraser une correction manuelle faite par l'admin
            # depuis la page Gestion des joueurs à un import précédent.
            db.execute(
                "UPDATE players SET first_name = %s, last_name = %s, ppid_position = COALESCE(ppid_position, %s) WHERE id = %s",
                (first, last, ppid_pos, existing["id"]),
            )
            updated += 1
        else:
            db.execute(
                """INSERT INTO players (first_name, last_name, email, group_id, ppid_position, created_at)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (first, last, email, group_id, ppid_pos, datetime.utcnow().isoformat()),
            )
            created += 1
    db.commit()
    msg = f"Import terminé : {created} joueur{'s' if created != 1 else ''} ajouté{'s' if created != 1 else ''}, {updated} mis à jour."
    if uncategorized:
        msg += f" ⚠️ Poste non reconnu (groupe non assigné automatiquement) pour : {', '.join(uncategorized)}."
    if ppid_unresolved:
        msg += (
            f" ⚠️ Poste PPID pas assez précis pour distinguer automatiquement (ex. « 3ème ligne » sans aile/centre, "
            f"« Charnière » sans mêlée/ouverture) — à régler à la main dans le tableau ci-dessous pour : "
            f"{', '.join(ppid_unresolved)}."
        )
    flash(msg, "success")
    return redirect(url_for("admin_joueurs"))


# ---------------------------------------------------------------------------
# Synchronisation de l'effectif avec la liste officielle du club (fichier Excel
# « NOM Prénom / Poste / Mail ») : ajoute les nouveaux, met à jour nom/email/poste
# PPID/groupe des joueurs présents, et SUPPRIME ceux qui ne sont plus dans la liste
# (avec tout leur historique). Toujours en 2 temps : récapitulatif puis confirmation.
# ---------------------------------------------------------------------------

def _roster_rows_from_sheet(ws):
    """Lit la feuille Excel du club et renvoie (lignes, erreur). Chaque ligne :
    first_name, last_name, email, poste (texte brut de la colonne « Poste »)."""
    header_row, col_nom, col_poste, col_mail = None, None, None, None
    for r in range(1, min(ws.max_row, 10) + 1):
        for c in range(1, ws.max_column + 1):
            v = ws.cell(row=r, column=c).value
            if not isinstance(v, str):
                continue
            low = v.strip().lower()
            if "mail" in low:
                col_mail = c
            elif "poste" in low:
                col_poste = c
            elif "nom" in low and col_nom is None:
                col_nom = c
        if col_mail:
            header_row = r
            break
    if not header_row or not col_nom or not col_mail:
        return None, "Colonnes attendues introuvables (il faut au moins une colonne « NOM Prénom » et une colonne « Mail »)."
    rows, seen = [], set()
    for r in range(header_row + 1, ws.max_row + 1):
        nom_prenom = ws.cell(row=r, column=col_nom).value
        mail = ws.cell(row=r, column=col_mail).value
        poste = ws.cell(row=r, column=col_poste).value if col_poste else None
        if not nom_prenom:
            continue
        first, last = _split_player_name(str(nom_prenom).strip())
        if not last:
            continue
        email = str(mail or "").strip().lower()
        if not re.fullmatch(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+", email):
            email = ""  # email absent ou mal saisi (ex. « m,gazzotti@… ») : on garde celui du site
        key = _ppid_norm_name(first, last)
        if key in seen:
            continue
        seen.add(key)
        rows.append({"first_name": first, "last_name": last, "email": email, "poste": str(poste or "").strip()})
    if not rows:
        return None, "Aucun joueur trouvé dans le fichier."
    return rows, None


def _roster_target_position(poste, current):
    """Poste PPID à appliquer d'après la colonne « Poste » de la liste. Si le texte est
    trop vague (« 3ème L » sans aile/centre, « Arrière / Ailier »…), on garde le poste
    actuel quand il reste cohérent, sinon on prend le plus probable (3LA pour une 3ème ligne)."""
    pos = _classify_ppid_position(poste)
    if pos:
        return pos
    if _classify_player_position(poste) == "3ème ligne":
        return current if current in ("3LA", "3LC") else "3LA"
    return current


def _roster_sync_plan(db, rows):
    """Compare la liste au contenu de la base, sans rien modifier."""
    groups = {g["name"]: g["id"] for g in db.execute("SELECT id, name FROM player_groups").fetchall()}
    group_names = {v: k for k, v in groups.items()}
    players = db.execute("SELECT id, first_name, last_name, email, ppid_position, group_id FROM players").fetchall()
    by_email = {(p["email"] or "").strip().lower(): p for p in players}
    by_name = {_ppid_norm_name(p["first_name"], p["last_name"]): p for p in players}
    kept_ids, add, update, unchanged = set(), [], [], []
    for row in rows:
        site = (by_email.get(row["email"]) if row["email"] else None) \
            or by_name.get(_ppid_norm_name(row["first_name"], row["last_name"]))
        cat = _classify_player_position(row["poste"])
        group_name = _default_group_name_for_category(cat)
        if site is None:
            if not row["email"]:
                add.append(dict(row, ppid_position=_roster_target_position(row["poste"], None),
                                group_name=group_name, error="email manquant ou invalide : non ajouté"))
                continue
            add.append(dict(row, ppid_position=_roster_target_position(row["poste"], None), group_name=group_name, error=None))
            continue
        kept_ids.add(site["id"])
        new_pos = _roster_target_position(row["poste"], site["ppid_position"])
        new_group_id = groups.get(group_name, site["group_id"]) if group_name else site["group_id"]
        new_email = row["email"] or site["email"]
        owner = by_email.get(new_email)
        if owner is not None and owner["id"] != site["id"]:
            new_email = site["email"]  # email déjà pris par une autre fiche : on garde l'actuel
        changes = []
        if new_pos != site["ppid_position"]:
            changes.append(f"poste {site['ppid_position'] or '—'} → {new_pos or '—'}")
        if new_group_id != site["group_id"]:
            changes.append(f"groupe {group_names.get(site['group_id'], '—')} → {group_names.get(new_group_id, '—')}")
        if (new_email or "").lower() != (site["email"] or "").lower():
            changes.append(f"email → {new_email}")
        if (row["first_name"], row["last_name"]) != (site["first_name"], site["last_name"]):
            changes.append(f"nom → {row['first_name']} {row['last_name']}")
        item = {"id": site["id"], "first_name": row["first_name"], "last_name": row["last_name"],
                "email": new_email, "ppid_position": new_pos, "group_id": new_group_id, "changes": changes,
                "poste": row["poste"]}
        (update if changes else unchanged).append(item)
    delete = []
    for p in players:
        if p["id"] in kept_ids:
            continue
        counts = db.execute(
            """SELECT
                 (SELECT COUNT(*) FROM ppid_rugby_evals WHERE player_id = %(id)s) AS rugby,
                 (SELECT COUNT(*) FROM ppid_physical_evals WHERE player_id = %(id)s) AS physique,
                 (SELECT COUNT(*) FROM ppid_entretiens WHERE player_id = %(id)s) AS entretiens,
                 (SELECT COUNT(*) FROM charges_items WHERE player_id = %(id)s) AS taches,
                 (SELECT COUNT(*) FROM documents WHERE shared_player_id = %(id)s AND visibility = 'player') AS documents""",
            {"id": p["id"]},
        ).fetchone()
        delete.append({"id": p["id"], "first_name": p["first_name"], "last_name": p["last_name"],
                       "counts": dict(counts), "history": sum(dict(counts).values())})
    delete.sort(key=lambda d: (d["last_name"], d["first_name"]))
    return {"to_add": add, "to_update": update, "unchanged": unchanged, "to_delete": delete, "groups": groups}


def _render_roster_sync_preview(rows):
    db = get_db()
    plan = _roster_sync_plan(db, rows)
    return render_template("admin_effectif_sync.html", plan=plan,
                           rows_json=json.dumps(rows, ensure_ascii=False))


@app.route("/admin/joueurs/synchroniser", methods=["POST"])
@admin_required
def admin_joueurs_synchroniser():
    try:
        rows = json.loads(request.form.get("rows_json") or "[]")
        assert isinstance(rows, list) and rows
        rows = [{k: str(r.get(k) or "") for k in ("first_name", "last_name", "email", "poste")} for r in rows]
    except Exception:
        flash("Données de synchronisation illisibles : réimporte le fichier.", "error")
        return redirect(url_for("admin_joueurs"))
    # Seuls les joueurs affichés comme « à supprimer » sur le récapitulatif peuvent l'être.
    confirmed_ids = {int(x) for x in request.form.getlist("delete_ids") if str(x).isdigit()}
    db = get_db()
    plan = _roster_sync_plan(db, rows)  # recalculé : la base a pu bouger entre-temps
    now = datetime.utcnow().isoformat()
    added = 0
    for a in plan["to_add"]:
        if a["error"]:
            continue
        db.execute(
            """INSERT INTO players (first_name, last_name, email, group_id, ppid_position, created_at)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (a["first_name"], a["last_name"], a["email"], plan["groups"].get(a["group_name"]),
             a["ppid_position"], now),
        )
        added += 1
    for u in plan["to_update"]:
        db.execute(
            """UPDATE players SET first_name = %s, last_name = %s, email = %s, ppid_position = %s, group_id = %s
               WHERE id = %s""",
            (u["first_name"], u["last_name"], u["email"], u["ppid_position"], u["group_id"], u["id"]),
        )
    to_delete = [d["id"] for d in plan["to_delete"] if d["id"] in confirmed_ids]
    if to_delete:
        # Les documents partagés avec ces joueurs deviendraient orphelins (ON DELETE SET NULL) :
        # on les retire avec eux. Évaluations, entretiens et tâches partent en cascade.
        db.execute("DELETE FROM documents WHERE shared_player_id = ANY(%s) AND visibility = 'player'", (to_delete,))
        db.execute("DELETE FROM players WHERE id = ANY(%s)", (to_delete,))
    db.commit()
    flash(f"Effectif synchronisé : {added} ajouté(s), {len(plan['to_update'])} mis à jour, "
          f"{len(to_delete)} supprimé(s). {len(plan['to_add']) + len(plan['to_update']) + len(plan['unchanged']) - sum(1 for a in plan['to_add'] if a['error'])} joueurs dans l'effectif.",
          "success")
    return redirect(url_for("admin_joueurs"))


@app.route("/admin/joueurs/<int:player_id>/groupe", methods=["POST"])
@admin_required
def admin_joueurs_groupe(player_id):
    db = get_db()
    player = db.execute("SELECT * FROM players WHERE id = %s", (player_id,)).fetchone()
    if not player:
        abort(404)
    group_id = request.form.get("group_id") or None
    db.execute("UPDATE players SET group_id = %s WHERE id = %s", (group_id, player_id))
    db.commit()
    flash(f"Groupe mis à jour pour {player['first_name']} {player['last_name']}.", "success")
    return redirect(url_for("admin_joueurs"))


def _controle_xml():
    """Contrôle de cohérence des XML importés : noms de joueurs écrits différemment d'un match
    à l'autre (ou en double dans un match), groupes / labels présents dans certains matchs
    seulement, codes d'action rares, composition ou minutes manquantes."""
    import difflib
    from collections import Counter, defaultdict
    db = get_db()
    rows = db.execute("SELECT id, opponent, match_date, instances_json, composition_json, "
                      "player_match_stats_json FROM matches ORDER BY match_date, id").fetchall()
    matchs, joueurs_par_match = [], {}
    groupes = defaultdict(set)        # groupe -> ids des matchs
    labels = defaultdict(set)         # (groupe, texte) -> ids des matchs
    codes = defaultdict(set)          # catégorie d'action (hors joueurs) -> ids des matchs
    for r in rows:
        try:
            insts = json.loads(r["instances_json"] or "[]")
        except ValueError:
            insts = []
        noms = _new_convention_player_names(insts)
        joueurs_par_match[r["id"]] = noms
        for i in insts:
            if i.get("kind") != "player":
                codes[i.get("category") or i.get("code_raw")].add(r["id"])
            for lab in i.get("labels") or []:
                groupes[lab.get("group")].add(r["id"])
                labels[(lab.get("group"), lab.get("text"))].add(r["id"])
        try:
            comp = [c for c in json.loads(r["composition_json"] or "[]") if c]
        except ValueError:
            comp = []
        try:
            stats = json.loads(r["player_match_stats_json"] or "{}") or {}
        except ValueError:
            stats = {}
        sans_minutes = [c for c in comp if not (stats.get(c) or {}).get("minutes")]
        matchs.append({"id": r["id"], "titre": f"{r['match_date'] or '?'} · vs {r['opponent'] or '?'}",
                       "instances": len(insts), "joueurs": len(noms), "compo": len(comp),
                       "sans_minutes": sans_minutes})
    total = len(rows) or 1
    titre = {m["id"]: m["titre"] for m in matchs}
    # Noms de joueurs proches mais écrits différemment (dans un même match ou entre matchs)
    cle = lambda n: _name_key(n.split(".")[-1])
    tous = defaultdict(set)           # code exact -> matchs
    for mid, noms in joueurs_par_match.items():
        for n in noms:
            tous[n].add(mid)
    liste = sorted(tous)
    proches = []
    for a_i in range(len(liste)):
        for b_i in range(a_i + 1, len(liste)):
            a, b = liste[a_i], liste[b_i]
            ka, kb = cle(a), cle(b)
            sc = difflib.SequenceMatcher(None, ka, kb).ratio()
            sc = max(sc, difflib.SequenceMatcher(None, " ".join(sorted(ka.split())), " ".join(sorted(kb.split()))).ratio())
            if sc >= 0.8:
                ensemble = sorted(titre[m] for m in (tous[a] | tous[b]))
                meme_match = any(a in n and b in n for n in joueurs_par_match.values())
                proches.append({"a": a, "b": b, "score": round(sc * 100), "meme_match": meme_match,
                                "matchs_a": len(tous[a]), "matchs_b": len(tous[b])})
    proches.sort(key=lambda p: (-p["meme_match"], -p["score"]))
    # Joueurs vus dans un seul match
    uniques = sorted(((n, titre[next(iter(ms))]) for n, ms in tous.items() if len(ms) == 1),
                     key=lambda t: t[0])
    def rares(d, seuil):
        out = []
        for k, ms in d.items():
            if 0 < len(ms) < seuil and len(rows) >= 3:
                absents = [titre[m["id"]] for m in matchs if m["id"] not in ms]
                out.append({"nom": " / ".join(str(x) for x in (k if isinstance(k, tuple) else (k,)) if x),
                            "presents": len(ms), "absents": absents})
        return sorted(out, key=lambda x: (x["presents"], x["nom"]))
    return {"nb_matchs": len(rows), "matchs": matchs, "proches": proches, "uniques": uniques,
            "groupes_rares": rares(groupes, total),
            "labels_rares": [x for x in rares(labels, max(2, total // 2 + 1))][:60],
            "codes_rares": rares(codes, max(2, total // 2 + 1))[:40]}


@app.route("/admin/controle-xml")
@admin_required
def admin_controle_xml():
    return render_template("admin_controle_xml.html", c=_controle_xml())


@app.route("/admin/controle-discipline")
@admin_required
def admin_controle_discipline():
    """Discipline collective (page Discipline de chaque match) comparée aux anciennes pénalités des
    fiches individuelles (labels « Disciplines Off / Def » posés sur les codes joueurs)."""
    out = []
    for r in get_db().execute("SELECT id FROM matches ORDER BY COALESCE(match_date, created_at), id").fetchall():
        m = _get_match_or_404(r["id"])
        ins = m["instances"]
        if not ins:
            continue
        d = compute_discipline(ins, m.get("row_order"), m.get("player_match_stats"), m.get("composition"),
                               (m.get("manual_stats") or {}).get("discipline"))
        if not d or not d.get("team"):
            out.append({"m": m, "d": None})
            continue
        brut = [{k: v for k, v in i.items() if k != "_disc_ind"} for i in ins]
        ancien = {x["name"]: x["penalite_off"] + x["penalite_def"] for x in compute_player_attack_table(brut)["rows"]}
        lignes = []
        for row in d["rows"]:
            c, a_ = row["fautes"] or 0, ancien.get(row.get("code") or "", 0)
            if c or a_:
                lignes.append({"name": row["name"], "collectif": c, "ancien": a_, "ecart": c != a_,
                               "manuel": row["fautes"] != row["fautes_auto"]})
        total_joueurs = sum(l["collectif"] for l in lignes)
        out.append({"m": m, "d": d, "lignes": lignes, "equipe": d["team"].get("own"),
                    "sans_joueur": (d["team"].get("own") or 0) - total_joueurs,
                    "hors_pen": d.get("labels_hors_penalite") or 0,
                    "nb_ecarts": sum(1 for l in lignes if l["ecart"])})
    return render_template("admin_controle_discipline.html", matchs=out)


@app.route("/admin/controle-grille")
@admin_required
def admin_controle_grille():
    """Pour chaque match : codé avec l'ancienne grille individuelle (action = label « Joueurs Off »), la
    nouvelle (un groupe par action) ou un mélange des deux, + défauts de codage restants (action sans qualité,
    doublon, groupe inconnu). Lecture seule, sur les XML tels qu'importés."""
    out = []
    for r in get_db().execute("SELECT id FROM matches ORDER BY COALESCE(match_date, created_at), id").fetchall():
        m = _get_match_or_404(r["id"])
        # Instances telles qu'importées (avant la traduction de grille faite au chargement du match).
        brut = json.loads(get_db().execute("SELECT instances_json FROM matches WHERE id = %s", (r["id"],)).fetchone()["instances_json"] or "[]")
        m.pop("instances", None)
        if not brut:
            out.append({"m": m, "statut": "vide", "n_nv": 0, "n_anc": 0, "defauts": {}, "exemples": []})
            continue
        noms = _parser._new_convention_player_names(_parser.traduire_grille(brut))
        n_nv = n_anc = 0
        for inst in brut:
            if inst.get("code_raw") not in noms or not inst.get("labels"):
                continue
            if _parser._traduire_instance(inst):
                n_nv += 1
            elif any(_parser._normalize_tag(l.get("group")) == "JOUEURS OFF" for l in inst["labels"]):
                n_anc += 1
        statut = "nouvelle" if n_nv and not n_anc else ("mixte" if n_nv else ("ancienne" if n_anc else "aucun"))
        defauts, exemples = {}, []
        if n_nv:
            ctl = _parser.controle_codage(brut)
            for c in ctl:
                defauts[c["type"]] = defauts.get(c["type"], 0) + 1
            exemples = ctl[:8]
        out.append({"m": m, "statut": statut, "n_nv": n_nv, "n_anc": n_anc, "defauts": defauts, "exemples": exemples})
        del m, brut
    import gc
    gc.collect()
    return render_template("admin_controle_grille.html", matchs=out)


@app.route("/admin/postes-stats")
@admin_required
def admin_postes_stats():
    """Postes des joueurs vus dans les XML (pages Joueurs : classement et libellé « Poste »),
    modifiables un par un, y compris pour ceux qui ne sont pas dans le cahier d'entraînement."""
    db = get_db()
    noms = {}
    for row in db.execute("SELECT instances_json FROM matches").fetchall():
        try:
            insts = json.loads(row["instances_json"] or "[]")
        except ValueError:
            continue
        for n in _new_convention_player_names(insts):
            noms.setdefault(n.strip().casefold(), n.strip())
    forces = _stats_postes_forces()
    lignes = []
    for key, nom in noms.items():
        auto = None
        # poste « automatique » = ce que donneraient le site puis la liste du code, sans réglage manuel
        g._stats_postes_forces = {k: v for k, v in forces.items() if k != key}
        auto = _poste_effectif(nom)
        g._stats_postes_forces = forces
        lignes.append({"key": key, "nom": _joueur_nom_affiche(nom), "code": nom,
                       "auto": auto, "force": forces.get(key)})
    rang = {p: i for i, p in enumerate(STATS_POSTES)}
    lignes.sort(key=lambda l: (rang.get(l["force"] or l["auto"], len(rang)), l["nom"].casefold()))
    return render_template("admin_postes_stats.html", lignes=lignes, postes=STATS_POSTES)


@app.route("/admin/postes-stats/<path:code_key>", methods=["POST"])
@admin_required
def admin_postes_stats_save(code_key):
    poste = request.form.get("poste") or ""
    db = get_db()
    if poste and poste not in STATS_POSTES:
        abort(400)
    if poste:
        db.execute("""INSERT INTO stats_player_postes (code_key, name, poste) VALUES (%s, %s, %s)
                      ON CONFLICT (code_key) DO UPDATE SET poste = EXCLUDED.poste, name = EXCLUDED.name""",
                   (code_key.strip().casefold(), request.form.get("name") or code_key, poste))
    else:
        db.execute("DELETE FROM stats_player_postes WHERE code_key = %s", (code_key.strip().casefold(),))
    db.commit()
    return redirect(url_for("admin_postes_stats") + "#" + code_key)


@app.route("/admin/joueurs/<int:player_id>/poste-ppid", methods=["POST"])
@admin_required
def admin_joueurs_poste_ppid(player_id):
    db = get_db()
    player = db.execute("SELECT * FROM players WHERE id = %s", (player_id,)).fetchone()
    if not player:
        abort(404)
    poste = request.form.get("ppid_position") or None
    if poste and poste not in PPID_POSITIONS:
        abort(400)
    db.execute("UPDATE players SET ppid_position = %s WHERE id = %s", (poste, player_id))
    db.commit()
    flash(f"Poste PPID mis à jour pour {player['first_name']} {player['last_name']}.", "success")
    return redirect(url_for("admin_joueurs"))


@app.route("/admin/joueurs/<int:player_id>/reinitialiser-mdp", methods=["POST"])
@admin_required
def admin_joueurs_reset_password(player_id):
    db = get_db()
    player = db.execute("SELECT * FROM players WHERE id = %s", (player_id,)).fetchone()
    if not player:
        abort(404)
    db.execute("UPDATE players SET password_hash = NULL WHERE id = %s", (player_id,))
    db.commit()
    flash(f"Mot de passe réinitialisé pour {player['first_name']} {player['last_name']} : il en choisira un nouveau à sa prochaine connexion.", "success")
    return redirect(url_for("admin_joueurs"))


@app.route("/admin/joueurs/<int:player_id>/supprimer", methods=["POST"])
@admin_required
def admin_joueurs_supprimer(player_id):
    db = get_db()
    player = db.execute("SELECT * FROM players WHERE id = %s", (player_id,)).fetchone()
    if not player:
        abort(404)
    db.execute("DELETE FROM players WHERE id = %s", (player_id,))
    db.commit()
    flash(f"Compte de {player['first_name']} {player['last_name']} supprimé.", "success")
    return redirect(url_for("admin_joueurs"))


@app.route("/admin/staff/ajouter", methods=["POST"])
@admin_required
def admin_staff_ajouter():
    first_name = request.form.get("first_name", "").strip()
    last_name = request.form.get("last_name", "").strip()
    email = request.form.get("email", "").strip().lower()
    if not first_name or not last_name or not email:
        flash("Merci d'indiquer un prénom, un nom et un email.", "error")
        return redirect(url_for("admin_joueurs"))
    db = get_db()
    if db.execute("SELECT 1 FROM staff_accounts WHERE email = %s", (email,)).fetchone():
        flash("Un accès existe déjà avec cet email.", "error")
        return redirect(url_for("admin_joueurs"))
    if db.execute("SELECT 1 FROM players WHERE email = %s", (email,)).fetchone():
        flash("Cet email est déjà celui d'un compte joueur.", "error")
        return redirect(url_for("admin_joueurs"))
    scope = request.form.get("scope") if request.form.get("scope") in STAFF_SCOPES else "complet"
    db.execute(
        """INSERT INTO staff_accounts
           (first_name, last_name, email, password_hash, scope, created_by, created_at, must_change_password)
           VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE)""",
        (first_name, last_name, email, generate_password_hash(STAFF_DEFAULT_PASSWORD), scope,
         session.get("user_email", ""), datetime.utcnow().isoformat()),
    )
    db.commit()
    flash(f"Accès créé pour {first_name} {last_name} — email : {email}, "
          f"mot de passe par défaut : {STAFF_DEFAULT_PASSWORD} (à lui communiquer ; "
          f"il/elle devra en choisir un personnel dès la première connexion).", "success")
    return redirect(url_for("admin_joueurs"))


@app.route("/admin/staff/<int:staff_id>/reinitialiser-mdp", methods=["POST"])
@admin_required
def admin_staff_reset_password(staff_id):
    db = get_db()
    staff = db.execute("SELECT * FROM staff_accounts WHERE id = %s", (staff_id,)).fetchone()
    if not staff:
        abort(404)
    db.execute("UPDATE staff_accounts SET password_hash = %s, must_change_password = TRUE WHERE id = %s",
               (generate_password_hash(STAFF_DEFAULT_PASSWORD), staff_id))
    db.commit()
    flash(f"Mot de passe réinitialisé pour {staff['first_name']} {staff['last_name']} — "
          f"mot de passe par défaut : {STAFF_DEFAULT_PASSWORD} (à lui communiquer ; "
          f"il/elle devra en choisir un nouveau dès la prochaine connexion).", "success")
    return redirect(url_for("admin_joueurs"))


@app.route("/staff/mot-de-passe", methods=["GET", "POST"])
def staff_changer_mdp():
    """Étape obligatoire à la première connexion d'un accès staff (ou après une
    réinitialisation) : impossible d'atteindre le cahier d'entraînement tant que ce
    mot de passe par défaut n'a pas été remplacé par un mot de passe personnel."""
    if session.get("staff_scope") not in STAFF_SCOPES:
        abort(404)
    if request.method == "POST":
        nouveau = request.form.get("password", "")
        confirmation = request.form.get("password_confirm", "")
        if len(nouveau) < 8:
            flash("Le mot de passe doit contenir au moins 8 caractères.", "error")
            return render_template("staff_changer_mdp.html")
        if nouveau == STAFF_DEFAULT_PASSWORD:
            flash("Choisis un mot de passe différent du mot de passe par défaut.", "error")
            return render_template("staff_changer_mdp.html")
        if nouveau != confirmation:
            flash("Les deux mots de passe saisis ne correspondent pas.", "error")
            return render_template("staff_changer_mdp.html")
        db = get_db()
        db.execute(
            "UPDATE staff_accounts SET password_hash = %s, must_change_password = FALSE WHERE email = %s",
            (generate_password_hash(nouveau), session.get("user_email", "")),
        )
        db.commit()
        session["staff_must_change_password"] = False
        flash("Mot de passe personnel enregistré — ressers-t'en pour te reconnecter la prochaine fois.", "success")
        return redirect(url_for("cahier_charges") if session.get("staff_scope") == "cahier" else url_for("landing"))
    return render_template("staff_changer_mdp.html")


@app.route("/admin/staff/<int:staff_id>/portee", methods=["POST"])
@admin_required
def admin_staff_scope(staff_id):
    scope = request.form.get("scope")
    if scope not in STAFF_SCOPES:
        abort(400)
    db = get_db()
    staff = db.execute("SELECT * FROM staff_accounts WHERE id = %s", (staff_id,)).fetchone()
    if not staff:
        abort(404)
    db.execute("UPDATE staff_accounts SET scope = %s WHERE id = %s", (scope, staff_id))
    db.commit()
    flash(f"Accès de {staff['first_name']} {staff['last_name']} : {STAFF_SCOPES[scope].lower()} "
          f"(effectif à sa prochaine connexion).", "success")
    return redirect(url_for("admin_joueurs"))


@app.route("/admin/staff/<int:staff_id>/supprimer", methods=["POST"])
@admin_required
def admin_staff_supprimer(staff_id):
    db = get_db()
    staff = db.execute("SELECT * FROM staff_accounts WHERE id = %s", (staff_id,)).fetchone()
    if not staff:
        abort(404)
    db.execute("DELETE FROM staff_accounts WHERE id = %s", (staff_id,))
    db.commit()
    flash(f"Accès supprimé pour {staff['first_name']} {staff['last_name']}.", "success")
    return redirect(url_for("admin_joueurs"))


@app.route("/admin/groupes/creer", methods=["POST"])
@admin_required
def admin_groupes_creer():
    name = request.form.get("name", "").strip()
    if not name:
        flash("Merci d'indiquer un nom de groupe.", "error")
        return redirect(url_for("admin_joueurs"))
    db = get_db()
    existing = db.execute("SELECT id FROM player_groups WHERE name = %s", (name,)).fetchone()
    if existing:
        flash(f"Le groupe « {name} » existe déjà.", "error")
        return redirect(url_for("admin_joueurs"))
    db.execute(
        "INSERT INTO player_groups (name, created_at) VALUES (%s, %s)",
        (name, datetime.utcnow().isoformat()),
    )
    db.commit()
    flash(f"Groupe « {name} » créé.", "success")
    return redirect(url_for("admin_joueurs"))


@app.route("/admin/groupes/<int:group_id>/supprimer", methods=["POST"])
@admin_required
def admin_groupes_supprimer(group_id):
    db = get_db()
    group = db.execute("SELECT * FROM player_groups WHERE id = %s", (group_id,)).fetchone()
    if not group:
        abort(404)
    db.execute("DELETE FROM player_groups WHERE id = %s", (group_id,))
    db.commit()
    flash(f"Groupe « {group['name']} » supprimé. Les joueurs de ce groupe n'ont plus de groupe assigné.", "success")
    return redirect(url_for("admin_joueurs"))

init_db()
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
