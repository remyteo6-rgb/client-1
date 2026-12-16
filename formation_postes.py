"""Plans de formation par défaut : Talonneur (2) et Demi de mêlée (9).

Contenu transcrit des protocoles Keynote de Téo. Tout reste modifiable depuis la page
(bouton « Modifier ») ; ce contenu n'est lu que tant qu'aucune modification n'a été enregistrée.
"""


def _c(famille, titre, items, num=""):
    return {"famille": famille, "num": num, "titre": titre, "items": list(items)}


def _cartes(sid, onglet, kicker, titre, cartes, sous_titre=""):
    return {"id": sid, "type": "cartes", "onglet": onglet, "kicker": kicker, "titre": titre,
            "sous_titre": sous_titre, "cartes": cartes}


def _crit(nom, detail=""):
    return {"nom": nom, "detail": detail, "note": 0}


# ------------------------------------------------------------------ Talonneur (2)
def _jour(jour, n, type_, focus, repere=""):
    return {"jour": jour, "repere": repere, "valeur": f"{n} lancers", "frappes": n, "type": type_,
            "gras": "Focus", "desc": focus}


TALONNEUR = {
    "titre": "Plan de formation — Talonneur",
    "sous_titre": "Lanceur en formation · saison 2026-2027",
    "sections": [
        _cartes("profil", "Profil", "TALONNEUR · PROFIL", "LANCEUR EN FORMATION", [
            _c("technique", "Objectif", [
                "Créer l'automatisation du geste de lancer sur toutes les zones",
                "Améliorer rapidement le geste de lancer"], "01"),
            _c("physique", "Volume recommandé", [
                "250 lancers minimum par semaine, répartis sur 5 séances",
                "Maximiser la répétition pour favoriser l'automatisation du geste",
                "Ajuster selon l'évaluation continue"], "02"),
            _c("mental", "Qualité avant tout", [
                "Rester attentif à la qualité de chaque lancer",
                "Éviter la formation de mauvaises habitudes"], "03"),
            _c("tactique", "Évaluation", [
                "Deux situations : zones 1 → 5, puis zones 5 → 1",
                "6 lancers consécutifs par zone, épuisette à 4,50 m",
                "Résultats dans l'onglet « Fiche d'évaluation »"], "04"),
        ], "Saison 2026-2027 · projet de jeu"),
        {
            "id": "semaine", "type": "semaine", "onglet": "Semaine type",
            "kicker": "TALONNEUR · PROTOCOLE D'ENTRAÎNEMENT", "titre": "SEMAINE TYPE",
            "sous_titre": "5 séances · 250 lancers par semaine",
            "jours": [
                _jour("LUN", 40, "routine", "Réactiver la routine et corriger les zones faibles du match"),
                _jour("MAR", 60, "intense", "Créer l'automatisation sur toutes les zones"),
                _jour("MER", 70, "intense", "Créer l'automatisation sur toutes les zones"),
                _jour("JEU", 50, "routine", "Créer l'automatisation sur toutes les zones"),
                _jour("VEN", 30, "leger", "Maîtriser le game plan"),
            ],
            "note_barres": "Hauteur des barres = nombre de lancers du jour.",
            "cycle_titre": "", "cycle": [],
            "regles_titre": "RÈGLES DE CHARGE",
            "regles": [
                {"titre": "250 lancers / semaine minimum", "desc": "répartis sur 5 séances"},
                {"titre": "La qualité avant le volume", "desc": "chaque lancer compte, pour ne pas créer de mauvaises habitudes"},
            ],
            "unite": "lancers",
        },
        _cartes("situations", "Situations d'évaluation", "TALONNEUR · ÉVALUATION", "SITUATIONS D'ÉVALUATION", [
            _c("technique", "Situation 515 · zones 1 → 5", [
                "Le lanceur effectue 6 lancers consécutifs par zone",
                "Ordre : zone 1, puis 2, 3, 4 et 5",
                "Épuisette montée à une hauteur de 4,50 m",
                "Zone 1 : c'est la personne à l'épuisette qui déclenche, pas le lanceur",
                "Autres zones : le talonneur déclenche et l'épuisette va chercher le ballon"], "515"),
            _c("tactique", "Situation 155 · zones 5 → 1", [
                "Le lanceur effectue 6 lancers consécutifs par zone",
                "Ordre : zone 5, puis 4, 3, 2 et 1",
                "Épuisette montée à une hauteur de 4,50 m",
                "Zone 1 : c'est la personne à l'épuisette qui déclenche, pas le lanceur",
                "Autres zones : le talonneur déclenche et l'épuisette va chercher le ballon"], "155"),
        ]),
        {
            "id": "evaluation", "type": "grille", "onglet": "Fiche d'évaluation",
            "kicker": "TALONNEUR · SUIVI ÉVALUATION", "titre": "FICHE D'ÉVALUATION",
            "champs": ["Nom et prénom", "Date"], "echelle": 6,
            "familles": [
                {"code": "A", "nom": "Situation 515 · zones 1 → 5", "famille": "technique",
                 "criteres": [_crit(f"Zone {z}", "lancers réussis sur 6") for z in (1, 2, 3, 4, 5)]},
                {"code": "B", "nom": "Situation 155 · zones 5 → 1", "famille": "tactique",
                 "criteres": [_crit(f"Zone {z}", "lancers réussis sur 6") for z in (5, 4, 3, 2, 1)]},
            ],
            "pied": ["Points forts", "Axes de travail", "Synthèse"],
        },
    ],
}


# ------------------------------------------------------------------ Demi de mêlée (9)
DEMI_MELEE = {
    "titre": "Plan de formation — Demi de mêlée",
    "sous_titre": "Les fondamentaux du numéro 9",
    "sections": [
        _cartes("profil", "Profil", "DEMI DE MÊLÉE · PROFIL", "LES FONDAMENTAUX DU 9", [
            _c("technique", "La passe", [
                "Tout ce que fait le 9 commence par une passe propre, rapide et précise",
                "Le ballon arrive à bonne hauteur, dans les mains du joueur",
                "Un ballon vite sorti donne de l'avance à l'attaque",
                "La passe se répète à gauche comme à droite, sous pression"], "01"),
            _c("technique", "Le jeu au pied", [
                "Frapper, chasser en équipe, regagner le ballon",
                "Gagner le terrain et mettre l'adversaire sous pression",
                "Un jeu au pied de qualité fait reculer l'adversaire",
                "Le coup de pied n'a de valeur que si notre joueur en poursuite est en position"], "02"),
            _c("tactique", "La gestion de match", [
                "Lire le jeu : repérer les espaces et le rapport de force",
                "Choisir le bon jeu : passe, jeu au pied ou jeu près des rucks",
                "Mener les avants : communiquer, organiser, donner le tempo"], "03"),
            _c("physique", "Les qualités athlétiques", [
                "Réactivité et accélération sur les premiers mètres",
                "Endurance : courir d'un regroupement à l'autre, du début à la fin",
                "Répétition : enchaîner les efforts intenses sans perdre en qualité"], "04"),
            _c("mental", "Sang-froid et détermination", [
                "Sang-froid : rester lucide quand le match s'accélère",
                "Concentration : garder le même niveau de précision à chaque action",
                "Détermination : ne jamais lâcher, même quand le score est défavorable"], "05"),
            _c("defense", "La défense", [
                "Toujours attentif autour des rucks, des mêlées et des touches",
                "Vif au démarrage : réagir en un instant pour fermer l'espace",
                "Protéger les espaces autour des regroupements",
                "Empêcher l'adversaire de franchir la ligne d'avantage"], "06"),
        ], "Vigilant, vif au démarrage, capable de protéger les espaces autour des regroupements"),
        _cartes("passes", "Passes", "DEMI DE MÊLÉE · TECHNIQUE", "QUALITÉ DES PASSES", [
            _c("technique", "Placement des pieds", [
                "Pied intérieur près du ballon pour une base stable",
                "Pied extérieur pointé vers la cible : les hanches s'ouvrent naturellement vers la passe"], "01"),
            _c("technique", "Les mains", [
                "Deux mains bien écartées sur le ballon, prise ferme, doigts ouverts",
                "Main avant = le volant (direction)",
                "Main arrière = l'accélérateur (vitesse et rotation)"], "02"),
            _c("technique", "Position du corps", [
                "Rester bas, genoux fléchis, hanches face à la cible",
                "Haut du corps tourné vers le receveur",
                "La puissance vient du centre du corps (les jambes), pas des seuls bras"], "03"),
            _c("technique", "Lâcher et accompagnement", [
                "Pousser les mains droit vers la cible, doigts et bras pointés vers le receveur",
                "Pas de mouvement de cuillère, ne pas soulever le ballon",
                "Rotation avec une inclinaison de 30° : le ballon reste longtemps en l'air jusqu'aux mains du receveur"], "04"),
            _c("physique", "Après la passe", [
                "Rester bas jusqu'à ce que la passe soit terminée",
                "Puis exploser comme un sprinteur hors des blocs",
                "Suivre pour gagner la course à la phase suivante"], "05"),
            _c("tactique", "Sortie du ballon d'un ruck", [
                "Très collé au porteur : le ballon sort en moins de 3 secondes",
                "Demander une très bonne présentation du ballon",
                "Ballon disponible : être bien placé pour une passe rapide vers la cible",
                "Ballon lent et sous pression : s'adapter avec le corps pour le sortir",
                "Transférer son poids et ses mains vers le coéquipier ou la cible",
                "Travailler dur pendant les 5 m qui suivent la passe"], "06"),
            _c("tactique", "Sortie du ballon d'une mêlée", [
                "Bonne introduction du ballon en mêlée",
                "Suivre le ballon jusqu'aux pieds du numéro 8",
                "Adaptation du corps pour mettre le ballon dans les mains du coéquipier avec précision",
                "Transférer son poids et ses mains vers le coéquipier ou la cible",
                "Travailler dur pendant les 5 m qui suivent la passe"], "07"),
            _c("tactique", "Sortie du ballon d'une touche", [
                "Yeux fixés sur la trajectoire, de la sortie des mains du talonneur jusqu'au saut",
                "Rester dans l'axe du ballon, mains dirigées vers le ballon et vers le sauteur",
                "Attraper, faire un pas et transmettre depuis une position haute en prolongeant le geste",
                "Transférer son poids et ses mains vers le coéquipier ou la cible",
                "Travailler dur pendant les 5 m qui suivent la passe"], "08"),
        ], "Pieds, mains, corps et lâcher : les quatre clés d'une passe précise et rapide"),
        _cartes("jap", "Jeu au pied", "DEMI DE MÊLÉE · TECHNIQUE", "LE JEU AU PIED DU 9", [
            _c("technique", "Jeu au pied long", [
                "Objectif : gagner du territoire et mettre la défense sous pression",
                "Quand : ballon lent ou rapide, pour transférer la pression",
                "Comment : frapper depuis la base du ruck, coup de pied tendu",
                "Où : près de la touche, droit au-dessus du ruck ou dans l'espace, avec une ligne de chasse qui gagne du territoire"], "01"),
            _c("tactique", "Jeu au pied pour disputer", [
                "Objectif : un temps de suspension vaut mieux que la distance, nos chasseurs peuvent disputer le ballon",
                "Quand : depuis la base du ruck, quand nos avants sont sous pression",
                "Comment : frapper sur le côté du ruck, ballon lâché haut, frappé haut (grenade)",
                "Où : viser le côté de la touche, là où nos chasseurs peuvent le disputer"], "02"),
            _c("mental", "Jeu au pied pour attaquer", [
                "Utiliser des coups de pied rasants (snake) et par-dessus (chip)",
                "Objectif : percer une défense montante"], "03"),
            _c("physique", "Les 5 points de la frappe", [
                "Pied : pied d'appui à côté du ballon, tête immobile, yeux sur le ballon, épaules face à la cible",
                "Mains : prendre le ballon à deux mains et atteindre la position de frappe en un seul geste fluide",
                "Lâcher : ballon pointe vers le bas, lâché sans être lancé, le plus longtemps possible en contact avec les mains",
                "Contact : frapper avec le pied rigide, jambe tendue, tête baissée, corps compact",
                "Finition : accompagner avec une rotation des hanches vers la cible"], "04"),
            _c("neutre", "Avec les chasseurs", [
                "Jouer au pied avec un objectif : territoire, pression ou reprise de balle",
                "Dire aux chasseurs quand et où on frappe, et monter en ligne",
                "L'endroit sur le terrain détermine le coup de pied adapté"], "05"),
        ], "Frapper, chasser, mettre sous pression, regagner"),
        _cartes("gestion", "Gestion de match", "DEMI DE MÊLÉE · TACTIQUE", "LA GESTION DE MATCH", [
            _c("tactique", "01 · Lecture de jeu", [
                "Voir ce que la défense, l'équipe et l'horloge nous disent",
                "Vérifier la ligne, les nombres et l'espacement avant que la balle ne sorte",
                "Savoir où sont nos attaquants, nos arrières et l'espace, pour dominer la ligne défensive",
                "Score, chrono, position sur le terrain et météo"], "01"),
            _c("tactique", "02 · Contrôler le tempo", [
                "Décider quand accélérer le jeu et quand le ralentir",
                "Jouer vite quand la défense est désorganisée ou pas en place",
                "Prendre un moment pour se regrouper après une longue séquence",
                "Informer tôt le demi d'ouverture et les avants, pour que tout le monde bouge ensemble"], "02"),
            _c("tactique", "03 · Ajustements tactiques", [
                "Changer le plan quand il ne fonctionne pas",
                "Repérer ce qui fonctionne et ce qui ne fonctionne pas face à cette défense",
                "Changer d'option : porter, passer large ou jouer au pied",
                "Changer de schéma de jeu et reprendre le contrôle de l'équipe"], "03"),
            _c("neutre", "Les trois questions", [
                "Que me montre la défense ?",
                "Devons-nous aller plus vite ou plus lentement ?",
                "Qu'est-ce qui doit changer maintenant ?"], "04"),
            _c("defense", "La défense du 9", [
                "Anticiper la sortie du ballon et tous les dangers",
                "Voix claire et forte : garder la ligne soudée, éviter les trous, anticiper s'il faut monter ou glisser",
                "Connaître son rôle autour des premières phases de jeu et de l'organisation défensive",
                "S'engager dans une lutte physique pour l'équipe"], "05"),
        ], "Lecture du jeu, maîtrise du rythme, ajustements tactiques"),
        _cartes("physique-mental", "Physique et mental", "DEMI DE MÊLÉE · PHYSIQUE ET MENTAL", "PHYSIQUE ET MENTAL", [
            _c("physique", "01 · Explosivité et vitesse", [
                "Accélérer sur les premiers mètres",
                "Agilité, appuis et souplesse"], "01"),
            _c("physique", "02 · Puissance et impact", [
                "Dominer et être solide aux rucks et dans les duels"], "02"),
            _c("physique", "03 · Endurance spécifique", [
                "Enchaîner des sprints et des changements de direction",
                "Disponibilité, soutien, haute intensité et répétition des efforts"], "03"),
            _c("physique", "04 · Résistance à la fatigue et lucidité", [
                "Garder un rythme cardiaque maîtrisé pour conserver une exécution propre"], "04"),
            _c("mental", "01 · Résilience et gestion de l'erreur", [
                "Accepter immédiatement une erreur et basculer sur l'action suivante"], "05"),
            _c("mental", "02 · Lucidité sous fatigue et pression", [
                "Garder les idées claires pendant les efforts intenses",
                "Continuer son rôle de leader de jeu et assurer le contrôle du match",
                "Réussir son exécution technique"], "06"),
            _c("mental", "03 · Gestion des émotions", [
                "Canaliser et rester positif face aux provocations adverses et aux coéquipiers"], "07"),
            _c("mental", "04 · Engagement et esprit de sacrifice", [
                "Faire les efforts invisibles pour le collectif, même dans les moments difficiles"], "08"),
            _c("mental", "Concentration", [
                "Garder la tête levée pour analyser",
                "Rester focalisé sur des repères simples",
                "Attention sur les phases statiques",
                "Vigilance dans le money time"], "09"),
        ], "Répéter les efforts intenses et garder son sang-froid"),
        {
            "id": "semaine", "type": "semaine", "onglet": "Semaine type",
            "kicker": "DEMI DE MÊLÉE · PLANIFICATION", "titre": "SEMAINE TYPE",
            "sous_titre": "À compléter : charge de la semaine (passes, jeu au pied)",
            "jours": [
                {"jour": j, "repere": r, "valeur": "", "frappes": 0, "type": t, "gras": "", "desc": ""}
                for j, r, t in (("LUN", "J-5", "routine"), ("MAR", "J-4", "intense"), ("MER", "J-3", "intense"),
                                ("JEU", "J-2", "routine"), ("VEN", "J-1", "leger"), ("SAM", "Match", "match"))
            ],
            "note_barres": "Hauteur des barres = volume du jour (passes, jeu au pied).",
            "cycle_titre": "", "cycle": [],
            "regles_titre": "RÈGLES DE CHARGE", "regles": [], "unite": "passes",
        },
        {
            "id": "evaluation", "type": "grille", "onglet": "Fiche d'évaluation",
            "kicker": "DEMI DE MÊLÉE · ÉVALUATION JOUEUR", "titre": "FICHE DE POSTE",
            "champs": ["Joueur", "Poste : Demi de mêlée", "Date"], "echelle": 5,
            "familles": [
                {"code": "A", "nom": "Technique", "famille": "technique", "criteres": [
                    _crit("Qualité des passes", "Distribution : conquête / rucks / en général"),
                    _crit("Qualité des JAP", "Long / contestable / haut / en général"),
                    _crit("Lecture et prise d'info", "Identifier les intervalles, l'espace et les coéquipiers")]},
                {"code": "B", "nom": "Tactique", "famille": "tactique", "criteres": [
                    _crit("Game management", "Leader de jeu / contrôle de la vitesse du match"),
                    _crit("Les bons choix", "Petit détail : justesse et adaptation"),
                    _crit("Stratégie", "Préparation et exécution")]},
                {"code": "C", "nom": "Physique", "famille": "physique", "criteres": [
                    _crit("Efforts courus", "Distance sur les matchs"),
                    _crit("Vitesse", "Accélérations sur petits efforts (ruck-ruck)"),
                    _crit("Mobilité", "Adaptation et réaction")]},
                {"code": "D", "nom": "Mental", "famille": "mental", "criteres": [
                    _crit("Communication", "Entre 3/4 et les avants"),
                    _crit("Gestion du stress", "Confiance en soi / réaction après une faute"),
                    _crit("Concentration", "Sur 80 min / 50 à 70 passes")]},
            ],
            "pied": ["Points forts", "Axes de travail", "Synthèse"],
        },
    ],
}


# ------------------------------------------------------------------ Onglets « à compléter »
# Mêmes rubriques que le plan de l'ouvreur : structure prête, contenu à saisir en mode « Modifier ».
AC = "À compléter"


def _ac_objectifs(kicker):
    return {"id": "objectifs", "type": "objectifs", "onglet": "Objectifs · à compléter", "kicker": kicker,
            "titre": "OBJECTIFS", "sous_titre": "À compléter : niveau actuel et cible pour chaque compétence",
            "en_tetes": ["Compétence", "Actuel", "Cible"],
            "lignes": [{"nom": f"Compétence {i}", "espoir": AC, "cible": AC} for i in range(1, 6)],
            "niveaux_titre": "NIVEAUX DE PROGRESSION",
            "niveaux": [{"seuil": "", "titre": f"{i}. Niveau {i}", "desc": AC} for i in range(1, 5)],
            "note": ""}


def _ac_routine(kicker):
    return {"id": "routine", "type": "routine", "onglet": "Routine · à compléter", "kicker": kicker,
            "titre": "ROUTINE QUOTIDIENNE", "pastilles": ["Durée : à compléter"],
            "etapes": [{"titre": f"Étape {i}", "duree": 5, "desc": AC} for i in range(1, 5)],
            "bloc_titre": "BLOC TECHNIQUE DU JOUR", "bloc_en_tetes": ["Jour", "Bloc technique", "Consigne clé"],
            "blocs": [{"jour": j, "bloc": AC, "consigne": AC, "veille": False}
                      for j in ("Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi")],
            "pieds": [{"titre": "Repère 1", "desc": AC}, {"titre": "Repère 2", "desc": AC}, {"titre": "Repère 3", "desc": AC}]}


def _ac_tests(kicker):
    return {"id": "tests", "type": "evaluation", "onglet": "Batterie de tests · à compléter", "kicker": kicker,
            "titre": "BATTERIE DE TESTS", "duree": AC, "cadre_test": AC, "champs": ["Joueur", "Date"],
            "en_tetes": ["Test", "Mesure", "Résultat", "Barème", "Points"],
            "tests": [{"test": f"T{i}", "mesure": AC, "resultat": "__", "bareme": AC, "points": p}
                      for i, p in enumerate((20, 20, 20, 20, 10, 10), 1)],
            "t1_titre": "", "t1": [], "t1_note": "", "calcul_titre": "Calcul des points.", "calcul": AC,
            "score_titre": "Score composite", "pied": ["Point fort", "Point à travailler"]}


def _ac_cycle(sem):
    sem["cycle_titre"] = "CYCLE DE 6 SEMAINES"
    sem["cycle"] = [{"sem": s, "titre": t, "desc": AC} for s, t in
                    (("Semaines 1–2", "Construction"), ("Semaines 3–4", "Développement"),
                     ("Sem. 5", "Affûtage"), ("Sem. 6", "Test"))]
    if not sem.get("regles"):
        sem["regles"] = [{"titre": f"Règle de charge {i}", "desc": AC} for i in (1, 2)]
    sem["regles_titre"] = "RÈGLES DE CHARGE"


def _inserer(plan, sid, section, apres):
    ids = [s["id"] for s in plan["sections"]]
    plan["sections"].insert(ids.index(apres) + 1, section)


def _completer(plan, kicker, technique=None):
    if technique:
        _inserer(plan, "technique", technique, "profil")
    avant_semaine = [s["id"] for s in plan["sections"]][[s["id"] for s in plan["sections"]].index("semaine") - 1]
    _inserer(plan, "objectifs", _ac_objectifs(kicker + " · OBJECTIFS"), avant_semaine)
    for s in plan["sections"]:
        if s["id"] == "semaine":
            _ac_cycle(s)
    _inserer(plan, "routine", _ac_routine(kicker + " · ROUTINE"), "semaine")
    fin = [s["id"] for s in plan["sections"]]
    _inserer(plan, "tests", _ac_tests(kicker + " · ÉVALUATION"), fin[-2] if plan["sections"][-1]["id"] == "evaluation" else fin[-1])


_completer(TALONNEUR, "TALONNEUR", _cartes(
    "technique", "Technique · à compléter", "TALONNEUR · TECHNIQUE", "TECHNIQUE DU LANCER",
    [_c("technique", f"Point technique {i}", [AC], f"0{i}") for i in (1, 2, 3)],
    "À compléter : les points clés du geste de lancer"))
_completer(DEMI_MELEE, "DEMI DE MÊLÉE")
