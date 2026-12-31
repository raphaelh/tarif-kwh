"""Échéances des TRVE : alerte si la délibération attendue n'est pas trouvée.

Depuis 2023, les TRVE évoluent au 1er février et au 1er août ; la CRE publie
sa délibération ~2 semaines avant. Si, à J-7, aucune grille n'est connue pour
l'échéance, c'est que la découverte a échoué (page CRE modifiée, blocage…) ou
que le calendrier a changé : dans les deux cas, un humain doit regarder.
"""
from __future__ import annotations

from datetime import date, timedelta

ECHEANCES = ((2, 1), (8, 1))  # (mois, jour)
ALERTE_AVANT = timedelta(days=7)  # alerte à partir de J-7…
ALERTE_APRES = timedelta(days=45)  # …et jusqu'à J+45 (ensuite, l'échéance suivante prend le relais)


def echeance_surveillee(aujourd_hui: date) -> date | None:
    """Échéance dont la fenêtre d'alerte contient ``aujourd_hui``, sinon None."""
    for annee in (aujourd_hui.year - 1, aujourd_hui.year, aujourd_hui.year + 1):
        for mois, jour in ECHEANCES:
            d = date(annee, mois, jour)
            if d - ALERTE_AVANT <= aujourd_hui <= d + ALERTE_APRES:
                return d
    return None


def revision_manquante(registre: dict, option: str, aujourd_hui: date, reportees: set[date]) -> date | None:
    """Échéance sans grille connue pour ``option``, publiée dans etat.json ; None si tout est connu.

    De J-7 jusqu'à l'échéance suivante : contrairement à l'alerte, le signal ne s'éteint pas seul.
    ``reportees`` : échéances déclarées sans nouveau barème dans config/validations.json.
    """
    d = max(
        date(annee, mois, jour)
        for annee in (aujourd_hui.year - 1, aujourd_hui.year)
        for mois, jour in ECHEANCES
        if date(annee, mois, jour) - ALERTE_AVANT <= aujourd_hui
    )
    connues = registre.get("grilles", {}).get(option, {})
    if d in reportees or any(date.fromisoformat(x) >= d for x in connues):
        return None
    return d


def deliberation_manquante(registre: dict, aujourd_hui: date, reportees: set[date] = frozenset()) -> str | None:
    """Message d'alerte si aucune grille n'est connue pour l'échéance en cours."""
    d = echeance_surveillee(aujourd_hui)
    if d is None or d in reportees:
        return None
    # Une grille datée de l'échéance (ou un peu après) dans n'importe quelle source suffit.
    for dates in registre.get("grilles", {}).values():
        if any(d <= date.fromisoformat(x) <= d + ALERTE_APRES for x in dates):
            return None
    return (
        f"Aucune grille TRVE n'est connue pour l'échéance du {d:%d/%m/%Y} "
        f"(nous sommes le {aujourd_hui:%d/%m/%Y}). La délibération CRE est d'habitude publiée "
        "environ deux semaines avant.\n\n"
        "À vérifier :\n"
        "1. https://www.cre.fr/documents/deliberations.html : chercher « tarifs réglementés de vente d'électricité » ;\n"
        "2. si elle existe, ajouter l'URL de son annexe B à `config/sources.json` (`annexes_b_connues`) "
        "puis relancer la collecte, et signaler pourquoi la découverte automatique l'a manquée "
        "(journal du workflow) ;\n"
        "3. si la révision est reportée, ajouter l'échéance et le motif à `revisions_reportees` dans "
        "`config/validations.json`, puis fermer cette issue. D'ici là, `etat.json` publie "
        "`revision_manquante` et Home Assistant n'affiche plus les prix à partir de l'échéance."
    )
