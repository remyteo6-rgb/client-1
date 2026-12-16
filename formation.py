"""Plan de formation au poste : contenu par défaut (Ouvreur espoir, jeu au pied).

Tout est stocké en base dans `plans_formation.data` (JSON) dès que Téo modifie quelque chose ;
tant qu'il n'a rien changé, c'est ce contenu qui s'affiche. Chaque texte, chaque ligne et chaque
valeur chiffrée peut être modifié depuis la page (bouton « Modifier »).
"""
import copy

SLUG_DEFAUT = "ouvreur"
NOM_DEFAUT = "Ouvreur espoir"

DEFAUT = {
    "titre": "Plan de formation — Ouvreur espoir",
    "sous_titre": "Jeu au pied : du niveau espoir au standard Top 14",
    "sections": [
        {
            "id": "cadre", "type": "cadre", "onglet": "Cadre",
            "kicker": "OUVREUR ESPOIR · CADRE", "titre": "OBJECTIFS DU PLAN",
            "blocs": [
                {"titre": "Objectif global", "items": [
                    "Développer les compétences techniques du jeu au pied du joueur afin de maîtriser ses gestes et d'améliorer son efficacité individuelle."]},
                {"titre": "Objectifs spécifiques", "items": [
                    "Consolider ses acquis du jeu au pied",
                    "Acquérir une méthode de travail qui lui permettra de maîtriser ses gestes",
                    "Être efficace en fonction des situations proposées en match",
                    "Augmenter ses standards pour répondre aux exigences du haut niveau, notamment de l'UBB et du Top 14"]},
                {"titre": "Objectifs opérationnels", "items": [
                    "Protocole : routine quotidienne sur le jeu au pied (consolidation + développement)",
                    "Protocole : coup d'envoi (drop) et pénaltouche",
                    "Protocole : séance de perfectionnement",
                    "Intensité plus forte sur les séances : quantité, rapidité d'exécution",
                    "Travail sous contrainte, sous fatigue",
                    "Planification de performance : alternance du type de séance",
                    "Feed-back vidéo",
                    "Évaluations : tests + stats"]},
                {"titre": "Éléments d'évaluation", "items": [
                    "Tests terrain (batterie T1–T6) toutes les 6 semaines",
                    "Données de match : site",
                    "Vidéo des entraînements spécifiques et des matchs",
                    "Entretiens : feed-back",
                    "Bilan : comparer l'évolution et les standards de haut niveau"]},
                {"titre": "Plan d'actions", "items": [
                    "Exercices et planning : voir les onglets Semaine type et Routines"]},
            ],
        },
        {
            "id": "objectifs", "type": "objectifs", "onglet": "Objectifs",
            "kicker": "OUVREUR ESPOIR · OBJECTIFS", "titre": "CAP TOP 14",
            "sous_titre": "Du niveau espoir au standard visé, en 2 à 3 saisons · repères approximatifs",
            "en_tetes": ["Compétence", "Espoir", "Top 14"],
            "lignes": [
                {"nom": "Tir au but, réussite en match", "espoir": "65–72 %", "cible": "≥ 80 %"},
                {"nom": "Tir au but, portée utile", "espoir": "40–45 m", "cible": "50-55 m"},
                {"nom": "Routine de tir", "espoir": "> 60 s", "cible": "35-50 s"},
                {"nom": "Dégagement pied fort", "espoir": "45–50 m", "cible": "55-60 m+"},
                {"nom": "Dégagement pied faible", "espoir": "30–35 m", "cible": "40-45 m"},
                {"nom": "Touche dans une zone de 5 m", "espoir": "60 % (10 m)", "cible": "≥ 80 %"},
                {"nom": "Chandelle, temps de vol", "espoir": "3,8–4,2 s", "cible": "4,5-5 s"},
                {"nom": "Grubber dans 5 × 5 m", "espoir": "50 %", "cible": "≥ 75 %"},
                {"nom": "Diagonale exploitable", "espoir": "50 %", "cible": "≥ 70 %"},
                {"nom": "Drop à 40 m", "espoir": "35 m max", "cible": "40-45 m, ≥ 60 %"},
                {"nom": "Réception → frappe sous pression", "espoir": "1,4–1,6 s", "cible": "≤ 1,1-1,2 s"},
            ],
            "niveaux_titre": "NIVEAUX DE PROGRESSION",
            "niveaux": [
                {"seuil": "< 50", "titre": "1. Espoir en construction", "desc": ""},
                {"seuil": "50-69", "titre": "2. Espoir confirmé", "desc": "But en match ≥ 72 % sur 20 tirs"},
                {"seuil": "70-84", "titre": "3. Prêt pour le groupe pro", "desc": "But en match ≥ 77 %, T6 ≤ 1,2 s"},
                {"seuil": "85+", "titre": "4. Standard Top 14", "desc": "But en match ≥ 80 % sur 2 cycles consécutifs"},
            ],
            "note": "Score composite T1–T6 sur 100. Stagnation sur 2 cycles : revoir d'abord volume et récupération, puis un seul paramètre technique.",
        },
        {
            "id": "semaine", "type": "semaine", "onglet": "Semaine type",
            "kicker": "OUVREUR ESPOIR · PLANIFICATION", "titre": "SEMAINE TYPE",
            "sous_titre": "Match le samedi · 5 routines + 2 séances intenses · 220 à 280 frappes",
            "jours": [
                {"jour": "DIM", "repere": "J+1", "valeur": "0-25", "frappes": 12, "type": "repos", "gras": "", "desc": "Repos ou routine réduite si frais"},
                {"jour": "LUN", "repere": "J-5", "valeur": "40", "frappes": 40, "type": "routine", "gras": "", "desc": "Routine quotidienne"},
                {"jour": "MAR", "repere": "J-4", "valeur": "70", "frappes": 70, "type": "intense", "gras": "Séance A", "desc": "tir au but + routine courte"},
                {"jour": "MER", "repere": "J-3", "valeur": "60", "frappes": 60, "type": "intense", "gras": "Séance B", "desc": "tactique et décision"},
                {"jour": "JEU", "repere": "J-2", "valeur": "40", "frappes": 40, "type": "routine", "gras": "", "desc": "Routine quotidienne"},
                {"jour": "VEN", "repere": "J-1", "valeur": "25", "frappes": 25, "type": "leger", "gras": "", "desc": "Routine réduite, confiance"},
                {"jour": "SAM", "repere": "Match", "valeur": "15 + match", "frappes": 15, "type": "match", "gras": "", "desc": "Échauffement d'avant-match"},
            ],
            "note_barres": "Hauteur des barres = nombre de frappes du jour (environ).",
            "cycle_titre": "CYCLE DE 6 SEMAINES",
            "cycle": [
                {"sem": "Semaines 1–2", "titre": "Construction", "desc": "Priorité technique, séances intenses à 80 %, pied faible renforcé"},
                {"sem": "Semaines 3–4", "titre": "Développement", "desc": "Volume intense maximal, distances et pression en hausse"},
                {"sem": "Sem. 5", "titre": "Affûtage", "desc": "−40 % de volume, qualité seule"},
                {"sem": "Sem. 6", "titre": "Tests", "desc": "Batterie T1–T6 à la place de la Séance A"},
            ],
            "regles_titre": "RÈGLES DE CHARGE",
            "regles": [
                {"titre": "250 à 300 frappes / semaine", "desc": "dont 60 frappes maximales au plus"},
                {"titre": "Jamais d'intense à J-1 ni à J+1", "desc": "la routine légère reste possible"},
                {"titre": "+10 % de volume maximum", "desc": "d'une semaine à l'autre"},
                {"titre": "Gêne physique : −30 % de volume", "desc": "Copenhagen et ischios excentriques 2×/semaine"},
            ],
        },
        {
            "id": "routine", "type": "routine", "onglet": "Routine quotidienne",
            "kicker": "OUVREUR ESPOIR · JEU AU PIED", "titre": "ROUTINE QUOTIDIENNE",
            "pastilles": ["25 min", "5 à 6 jours / 7", "Effort ≤ 70 %", "1/3 pied faible"],
            "etapes": [
                {"titre": "Activation", "duree": 5, "desc": "Mobilité hanches et chevilles, fentes, balanciers de jambe. 10 lâchers de ballon sur le pied sans frappe."},
                {"titre": "Précision courte", "duree": 8, "desc": "À deux, 15 à 20 m. Spirales pied fort puis pied faible, cible : la poitrine du partenaire. 20 frappes."},
                {"titre": "Bloc du jour", "duree": 8, "desc": "10 à 15 frappes à effort moyen, selon le jour (tableau ci-dessous)."},
                {"titre": "Tir en routine", "duree": 4, "desc": "5 tirs à 22 m face aux poteaux, routine de match complète : pose, recul, respiration, frappe."},
            ],
            "bloc_titre": "BLOC TECHNIQUE DU JOUR",
            "bloc_en_tetes": ["Jour", "Bloc technique", "Consigne clé"],
            "blocs": [
                {"jour": "Lundi", "bloc": "Prise de balle et lâcher sur cible au sol", "consigne": "Ballon lâché, pas lancé", "veille": False},
                {"jour": "Mardi", "bloc": "Spirale longue à 70 %, deux pieds", "consigne": "Finir haut, épaule vers la cible", "veille": False},
                {"jour": "Mercredi", "bloc": "Grubbers et rasants dans un cerceau à 10–15 m", "consigne": "Pied posé à côté du ballon", "veille": False},
                {"jour": "Jeudi", "bloc": "Chandelles courtes, réception par le joueur lui-même", "consigne": "Temps de vol, pas distance", "veille": False},
                {"jour": "Vendredi", "bloc": "Drops à 22 m, pied fort et pied faible", "consigne": "Lâcher, rebond, frappe", "veille": False},
                {"jour": "Samedi / J-1", "bloc": "Réduit : étapes 01, 02 et 04 seulement", "consigne": "Confiance, aucun ajustement", "veille": True},
            ],
            "pieds": [
                {"titre": "30 à 50 frappes", "desc": "sous-maximales par jour"},
                {"titre": "Un seul point technique", "desc": "travaillé à la fois"},
                {"titre": "Carnet : 2 min", "desc": "frappes, tirs réussis, sensation 1–5"},
            ],
        },
        {
            "id": "ce", "type": "routine", "onglet": "Coup d'envoi / renvoi",
            "kicker": "OUVREUR ESPOIR · JEU AU PIED · ROUTINE QUOTIDIENNE", "titre": "COUP D'ENVOI / DE RENVOI",
            "pastilles": ["25 min", "2 à 3 jours / 7", "Effort ≤ 70 %", "Drop-kick, 30 à 40 frappes"],
            "etapes": [
                {"titre": "Activation", "duree": 5, "desc": "Mobilité hanches et chevilles, fentes, balanciers de jambe. 10 lâchers de ballon sur le pied sans frappe."},
                {"titre": "Drop de précision", "duree": 6, "desc": "Drops courts à 15–20 m vers un cerceau au sol. 12 frappes, dont 4 pied faible. Même rythme à chaque fois."},
                {"titre": "Bloc du jour", "duree": 10, "desc": "12 à 15 renvois depuis le centre ou les 22 m, selon le jour (tableau ci-dessous). Chrono du temps de vol."},
                {"titre": "Renvoi en routine", "duree": 4, "desc": "5 renvois avec la routine de match : placement, regard cible, signal aux avants, frappe."},
            ],
            "bloc_titre": "BLOC TECHNIQUE DU JOUR",
            "bloc_en_tetes": ["Jour", "Bloc technique", "Consigne clé"],
            "blocs": [
                {"jour": "Lundi", "bloc": "Renvoi court contestable, retombée à 12–15 m près de la touche", "consigne": "Temps de vol ≥ 4 s, sauteur sous le ballon", "veille": False},
                {"jour": "Mardi", "bloc": "Renvoi long, retombée entre les 22 m adverses et l'en-but", "consigne": "Hauteur d'abord, laisser monter le rideau", "veille": False},
                {"jour": "Mercredi", "bloc": "Changement de côté : même course d'élan, deux cibles", "consigne": "Ne rien annoncer avec le corps", "veille": False},
                {"jour": "Jeudi", "bloc": "Renvois aux 22 m et depuis l'en-but : long en touche ou court contestable", "consigne": "Choisir avant de poser, pas en frappant", "veille": False},
                {"jour": "Vendredi", "bloc": "Cible annoncée au dernier moment par l'entraîneur", "consigne": "Routine identique, cible variable", "veille": False},
                {"jour": "Samedi / J-1", "bloc": "Réduit : étapes 01, 02 et 04 seulement", "consigne": "Confiance, aucun ajustement", "veille": True},
            ],
            "pieds": [
                {"titre": "Au moins 10 m", "desc": "sinon le renvoi est rejoué ou donne une mêlée"},
                {"titre": "Mesurer 2 chiffres", "desc": "temps de vol et retombée dans la zone"},
                {"titre": "En match", "desc": "noter les renvois récupérés ou contestés"},
            ],
        },
        {
            "id": "evaluation", "type": "evaluation", "onglet": "Fiche d'évaluation",
            "kicker": "BATTERIE T1–T6 · TOUTES LES 6 SEMAINES", "titre": "FICHE D'ÉVALUATION",
            "duree": "Durée : environ 75 min", "cadre_test": "Même terrain, même ballon",
            "champs": ["Joueur", "Date", "Cycle n°", "Vent (sens, force)"],
            "en_tetes": ["Test", "Mesure", "Résultat", "Barème Top 14", "Points"],
            "tests": [
                {"test": "T1 Grille de tir", "mesure": "Réussites sur 20 tirs (5 positions × 4)", "resultat": "__ / 20", "bareme": "17/20", "points": 30},
                {"test": "T2 Portée au but", "mesure": "Distance max avec 3/5 (40 / 45 / 50 / 55 m)", "resultat": "__ m", "bareme": "55 m", "points": 15},
                {"test": "T3 Dégagement", "mesure": "Moyenne des 3 meilleures sur 5, chaque pied", "resultat": "F __ m · f __ m", "bareme": "60 / 45 m", "points": 15},
                {"test": "T4 Précision tactique", "mesure": "Frappes dans la zone : 5 touches, 5 grubbers, 5 diagonales, 5 chandelles", "resultat": "__ / 20", "bareme": "16/20", "points": 20},
                {"test": "T5 Temps de vol", "mesure": "Moyenne de 5 chandelles contestables", "resultat": "__ s", "bareme": "4,8 s", "points": 10},
                {"test": "T6 Sous pression", "mesure": "6 réceptions, défenseur à 10 m : temps et réussite", "resultat": "__ s · __ / 6", "bareme": "1,1 s · 5/6", "points": 10},
            ],
            "t1_titre": "DÉTAIL T1 · COCHER CHAQUE TIR RÉUSSI",
            "t1": [
                {"dist": "22 m", "axe": "Axe", "tirs": 4},
                {"dist": "32 m", "axe": "Axe", "tirs": 4},
                {"dist": "40 m", "axe": "Axe", "tirs": 4},
                {"dist": "32 m", "axe": "15 m touche gauche", "tirs": 4},
                {"dist": "32 m", "axe": "15 m touche droite", "tirs": 4},
            ],
            "t1_note": "60 s maximum par tir, chrono de la pose au contact.",
            "calcul_titre": "Calcul des points.",
            "calcul": "Niveau de départ du premier test = 0 point ; barème Top 14 = points max ; entre les deux, au prorata. Exemple T3 : départ 47 m, cible 60 m, 53 m ≈ 7 points sur 15.",
            "score_titre": "Score composite",
            "pied": ["Point fort", "Point à travailler", "Objectif chiffré du cycle suivant"],
        },
    ],
}


def plan_defaut(slug=None):
    return copy.deepcopy(DEFAUTS.get(slug or SLUG_DEFAUT, {}).get("data", DEFAUT))


from formation_postes import TALONNEUR, DEMI_MELEE  # noqa: E402

# Plans fournis d'office (slug -> nom + contenu) ; l'ordre est celui des boutons de la page.
DEFAUTS = {
    SLUG_DEFAUT: {"nom": NOM_DEFAUT, "data": DEFAUT},
    "talonneur": {"nom": "Talonneur", "data": TALONNEUR},
    "demi-de-melee": {"nom": "Demi de mêlée", "data": DEMI_MELEE},
}

TYPES_VALIDES = ("cadre", "objectifs", "semaine", "routine", "evaluation", "cartes", "grille")
FAMILLES = ("technique", "tactique", "physique", "mental", "defense", "neutre")


def valider(data):
    """Contrôle léger d'un plan reçu du navigateur : bonne forme, rien d'exotique."""
    if not isinstance(data, dict) or not isinstance(data.get("sections"), list) or not data["sections"]:
        return False
    for s in data["sections"]:
        if not isinstance(s, dict) or s.get("type") not in TYPES_VALIDES:
            return False
    return True


# Gabarits vides pour « + Ajouter un onglet » (un par type de page).
MODELES = {
    "cadre": {"type": "cadre", "onglet": "Nouvel onglet", "kicker": "POSTE", "titre": "NOUVELLE PAGE",
              "blocs": [{"titre": "Titre du bloc", "items": ["Première ligne"]}]},
    "objectifs": {"type": "objectifs", "onglet": "Nouveaux objectifs", "kicker": "POSTE · OBJECTIFS", "titre": "NOUVEAUX OBJECTIFS",
                  "sous_titre": "", "en_tetes": ["Compétence", "Actuel", "Cible"],
                  "lignes": [{"nom": "", "espoir": "", "cible": ""}], "niveaux_titre": "NIVEAUX DE PROGRESSION",
                  "niveaux": [{"seuil": "< 50", "titre": "1. Niveau", "desc": ""}], "note": ""},
    "semaine": {"type": "semaine", "onglet": "Nouvelle semaine", "kicker": "POSTE · PLANIFICATION", "titre": "SEMAINE",
                "sous_titre": "", "jours": [{"jour": "LUN", "repere": "J-5", "valeur": "40", "frappes": 40, "type": "routine", "gras": "", "desc": ""}],
                "note_barres": "", "cycle_titre": "CYCLE", "cycle": [{"sem": "Semaines 1–2", "titre": "Phase", "desc": ""}],
                "regles_titre": "RÈGLES DE CHARGE", "regles": [{"titre": "", "desc": ""}]},
    "routine": {"type": "routine", "onglet": "Nouvelle routine", "kicker": "POSTE · ROUTINE", "titre": "NOUVELLE ROUTINE",
                "pastilles": ["25 min"], "etapes": [{"titre": "Étape", "duree": 5, "desc": ""}],
                "bloc_titre": "BLOC TECHNIQUE DU JOUR", "bloc_en_tetes": ["Jour", "Bloc technique", "Consigne clé"],
                "blocs": [{"jour": "Lundi", "bloc": "", "consigne": "", "veille": False}], "pieds": [{"titre": "", "desc": ""}]},
    "evaluation": {"type": "evaluation", "onglet": "Nouvelle fiche", "kicker": "BATTERIE DE TESTS", "titre": "FICHE D'ÉVALUATION",
                   "duree": "", "cadre_test": "", "champs": ["Joueur", "Date"],
                   "en_tetes": ["Test", "Mesure", "Résultat", "Barème", "Points"],
                   "tests": [{"test": "T1", "mesure": "", "resultat": "__", "bareme": "", "points": 100}],
                   "t1_titre": "DÉTAIL", "t1": [{"dist": "", "axe": "", "tirs": 4}], "t1_note": "",
                   "calcul_titre": "Calcul des points.", "calcul": "", "score_titre": "Score composite",
                   "pied": ["Point fort", "Point à travailler"]},
    "cartes": {"type": "cartes", "onglet": "Nouveau thème", "kicker": "POSTE", "titre": "NOUVEAU THÈME", "sous_titre": "",
               "cartes": [{"famille": "technique", "num": "01", "titre": "Titre de la carte", "items": ["Première ligne"]}]},
    "grille": {"type": "grille", "onglet": "Nouvelle fiche à notes", "kicker": "POSTE · ÉVALUATION", "titre": "FICHE D'ÉVALUATION",
               "champs": ["Joueur", "Date"], "echelle": 5,
               "familles": [{"code": "A", "nom": "Famille", "famille": "technique",
                             "criteres": [{"nom": "Critère", "detail": "", "note": 0}]}],
               "pied": ["Points forts", "Axes de travail", "Synthèse"]},
}
