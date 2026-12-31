"""Construction des JSON publiés dans docs/ à partir du registre."""
from __future__ import annotations

import copy
import json
import shutil
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import calendrier, reconcile, taxes
from .schema import OPTIONS, SCHEMA_VERSION

AVERTISSEMENT = (
    "Projet NON officiel, sans lien avec EDF, la CRE ou les pouvoirs publics. "
    "Données issues des publications officielles (délibérations CRE, grille Tarif Bleu EDF, "
    "open data CRE), sans garantie. Vérifiez sur votre facture."
)
OFFRE = "Tarif réglementé de vente d'électricité (TRVE) - Tarif Bleu résidentiel, France métropolitaine continentale"
UNITES = {
    "prix": "EUR/kWh",
    "abonnement_ht": "EUR/an",
    "abonnement_ttc": "EUR/an",
    "abonnement_ttc_mensuel": "EUR/mois",
}


VALIDATIONS = Path(__file__).resolve().parents[2] / "config" / "validations.json"


def charger_validations(path: Path = VALIDATIONS) -> set[tuple[str, str]]:
    """Grilles validées à la main (variation forte confirmée par un humain)."""
    if not path.exists():
        return set()
    return {(v["option"], v["date_effet"]) for v in json.loads(path.read_text(encoding="utf-8"))["validations"]}


def charger_revisions_reportees(path: Path = VALIDATIONS) -> set[date]:
    """Échéances (1er février, 1er août) passées sans nouveau barème, déclarées à la main."""
    return {date.fromisoformat(r["echeance"]) for r in json.loads(path.read_text(encoding="utf-8"))["revisions_reportees"]}


def grilles_validees(option: str, registre: dict, config_taxes: dict, aujourd_hui: date, alertes_jorf: list[dict], validations: set | None = None):
    """Recoupe toutes les grilles du registre : (grilles sans problème par date, problèmes par date, remarques)."""
    validations = charger_validations() if validations is None else validations
    dates = sorted(registre.get("grilles", {}).get(option, {}))
    ok: dict[str, dict] = {}
    problemes: dict[str, list[str]] = {}
    remarques: list[str] = []
    precedente = None
    for d in dates:
        obs = {s: reconcile.grille_from_dict(v) for s, v in registre["grilles"][option][d].items()}
        g, pb = reconcile.recouper(option, date.fromisoformat(d), obs, registre, config_taxes, aujourd_hui, alertes_jorf)
        if g:
            bloq, rem = reconcile.verifier_variation(g, precedente, len(obs), (option, d) in validations)
            pb += bloq
            remarques += rem
        if g:
            precedente = g  # on compare toujours à la grille immédiatement antérieure
        if pb:
            problemes[d] = pb
        else:
            ok[d] = g
    return ok, problemes, remarques


def evaluer_option(option: str, registre: dict, config_taxes: dict, aujourd_hui: date, alertes_jorf: list[dict], validations: set | None = None):
    """Renvoie (bloc publié ou None si bloqué, problèmes, remarques)."""
    ok, problemes, remarques = grilles_validees(option, registre, config_taxes, aujourd_hui, alertes_jorf, validations)

    passees = [d for d in ok if d <= aujourd_hui.isoformat()]
    futures = [d for d in ok if d > aujourd_hui.isoformat()]
    # TTC du jour : une taxe peut avoir changé depuis la date d'effet sans nouveau barème
    actuelle = taxes.reviser_ttc(ok[max(passees)], aujourd_hui, config_taxes) if passees else None
    prochaine = ok[min(futures)] if futures else None
    # Un problème sur la grille courante ou une grille plus récente bloque l'option.
    seuil = actuelle["date_effet"] if actuelle else ""
    bloquants = [p for d, pbs in problemes.items() if d >= seuil for p in pbs]
    if bloquants or not actuelle:
        if not actuelle and not bloquants:
            bloquants = [f"{option}: aucune grille en vigueur connue"]
        return None, bloquants, remarques

    opt = OPTIONS[option]
    bloc = {
        "option": option,
        "libelle": opt.libelle,
        "offre": OFFRE,
        "fournisseur": "EDF",
        "type_prix": "reglemente",
        "periodes": list(opt.periodes),
        "plages_horaires": opt.plages,
        "note": opt.note,
        "unites": UNITES,
        "actuelle": actuelle,
        "prochaine": prochaine,
    }
    return bloc, [], remarques


def _prix_communs(grille: dict) -> dict:
    """Remonte prix_ht / prix_ttc au niveau de la grille s'ils sont identiques pour toutes les puissances."""
    for champ in ("prix_ht", "prix_ttc"):
        valeurs = [p[champ] for p in grille["puissances"].values()]
        if valeurs and all(v == valeurs[0] for v in valeurs):
            grille[champ] = valeurs[0]
    return grille


def _grille_historique(debut: str, g: dict) -> dict:
    h = {
        "date_debut": debut,
        "date_fin": None,
        "statut": g["statut"],
        "ttc_estime": g["ttc_estime"],
        "sources": [{"type": s["type"], "url": s["url"]} for s in g["sources"]],
        "puissances": {
            k: {c: v for c, v in p.items() if c != "abonnement_ttc_mensuel"}
            for k, p in g["puissances"].items()
        },
    }
    if "revision_ttc" in g.get("taxes", {}):
        h["revision_ttc"] = g["taxes"]["revision_ttc"]
    return _prix_communs(h)


def _revisions(d: str, g: dict, bornes: set[str], aujourd_hui: date, config_taxes: dict | None) -> list[tuple[str, dict]]:
    """La grille du ``d``, puis une grille révisée à chaque changement de taxe avant la date d'effet suivante."""
    out = [(d, g)]
    if not config_taxes:
        return out
    suivante = min((b for b in bornes if b > d), default=None)
    changements = sorted({
        e["debut"]
        for serie in config_taxes.values() if isinstance(serie, list)
        for e in serie if isinstance(e, dict) and "debut" in e
        if d < e["debut"] <= aujourd_hui.isoformat() and (suivante is None or e["debut"] < suivante)
    })
    for c in changements:
        r = taxes.reviser_ttc(g, date.fromisoformat(c), config_taxes)
        if r is not g and r["puissances"] != out[-1][1]["puissances"]:
            out.append((c, r))
    return out


def taxes_annuelles(taxes_od: dict[str, dict]) -> dict[int, tuple[str, float]]:
    """Taxes au kWh (CSPE + TCFE) de chaque année d'avant 2023 : (date de la grille lue, valeur).

    Avant 2023, ces taxes ne changeaient qu'au 1er janvier : celles de l'année Y sont celles
    de la première grille open data datée de Y. Une date aux taxes incohérentes entre options
    (2022) ne fournit rien.
    """
    out: dict[int, tuple[str, float]] = {}
    for d, t in sorted(taxes_od.items()):
        if t["ecart"] <= reconcile.TOL_TAXES_OPTIONS:
            out.setdefault(int(d[:4]), (d, t["valeur"]))
    return out


# Variation annuelle sous laquelle on ne révise pas : l'indexation des TCFE (≈ 0,1 €/MWh)
# se confond avec le bruit d'arrondi de l'open data (jusqu'à 0,2 €/MWh entre deux grilles
# d'une même année). Les hausses de CSPE (3 €/MWh en 2014, 2015, 2016) passent largement.
SEUIL_REVISION_JANVIER = 0.0005  # €/kWh


def _revisions_janvier(grilles: list[dict], taxes_od: dict[str, dict], config_taxes: dict) -> list[dict]:
    """Avant 2023, une période révisée au 1er janvier quand la CSPE (ou la TVA, en 2014) a changé.

    Le TTC publié d'une grille (open data CRE, ou EJP calculé) est celui de sa date d'effet ;
    il reste valable jusqu'au 31 décembre. Au 1er janvier Y suivant, si les taxes au kWh de Y
    (lues dans l'open data) diffèrent, le TTC au kWh est recalculé avec elles. L'abonnement
    ne change pas (TVA à 5,5 % et taux de CTA stables sur la période).

    Deux exceptions :
    - 1er janvier 2022 : rien. La baisse de 2022 (bouclier tarifaire) date du 1er février, jour
      d'une nouvelle grille ; en janvier, CSPE + TCFE n'avaient quasiment pas bougé.
    - 1er janvier 2023 : la TCCFE entre dans l'accise, qui devient la seule taxe au kWh
      (1 €/MWh, bouclier) ; on prend l'accise de config/taxes.json (grille EDF EJP de février 2023).
    """
    annuelles = taxes_annuelles(taxes_od)
    debuts = sorted(g["date_debut"] for g in grilles)
    out = []
    for g in grilles:
        out.append(g)
        d = g["date_debut"]
        t0 = taxes_od.get(d)
        if d >= reconcile.DEBUT_TAXES_NATIONALES.isoformat() or t0 is None or "revision_ttc" in g:
            continue
        suivante = next((x for x in debuts if x > d), None)
        tva0 = taxes.tva_energie(date.fromisoformat(d), config_taxes)
        courante = g
        for annee in range(int(d[:4]) + 1, reconcile.DEBUT_TAXES_NATIONALES.year + 1):
            jan = date(annee, 1, 1)
            if suivante and jan.isoformat() >= suivante:
                break
            if annee == 2022:
                continue
            if annee == 2023:
                tax, _ = taxes.accise(jan, config_taxes)
                lue = "config/taxes.json (TCCFE intégrée à l'accise au 1er janvier 2023, taux de la grille EDF EJP de février 2023)"
            elif annee in annuelles:
                d_lue, tax = annuelles[annee]
                lue = f"l'open data CRE du {d_lue}"
            else:
                break  # taxes de l'année inconnues : on n'invente rien
            tva = taxes.tva_energie(jan, config_taxes)
            if abs(tax - t0["valeur"]) <= SEUIL_REVISION_JANVIER and tva == tva0:
                continue
            r = copy.deepcopy(courante)
            r["date_debut"], r["date_fin"] = jan.isoformat(), None
            r["ttc_estime"] = True
            for p in r["puissances"].values():
                p["prix_ttc"] = {per: taxes.kwh_ttc(v, tax, tva) for per, v in p["prix_ht"].items()}
            r.pop("prix_ttc", None)
            nom = "accise (TCFE comprises)" if annee >= 2023 else "taxes au kWh (CSPE + TCFE)"
            motifs = [f"{nom} au {jan} : {tax} €/kWh, d'après {lue}"]
            if tva != tva0:
                motifs.append(f"TVA sur l'énergie au {jan} : {tva:.1%}")
            r["revision_ttc"] = {"date": jan.isoformat(), "motifs": motifs}
            out.append(_prix_communs(r))
            courante, t0, tva0 = r, {"valeur": tax}, tva
    return out


def _corrections_taxes_kwh(grilles: list[dict], taxes_od: dict[str, dict], config_taxes: dict) -> list[dict]:
    """Taxes au kWh de l'open data reconnues fausses sur une partie de la période d'une grille
    (``corrections_taxes_kwh`` de config/taxes.json ; 2012 : CSPE de 2013 appliquée dès juillet).

    La grille qui commence à ``debut`` garde sa date de début ; son TTC au kWh est recalculé
    avec ``taxes_kwh`` jusqu'à ``fin`` (``correction_ttc``, ``ttc_estime``,
    statut ``en_vigueur``). Le lendemain de ``fin``, une période (``revision_ttc``) reprend
    les taxes de l'open data. Recalcul depuis le HT : sans effet si appliqué deux fois.
    """
    out = list(grilles)
    for c in config_taxes.get("corrections_taxes_kwh", []):
        g = next((x for x in out if x["date_debut"] == c["debut"]), None)
        t = taxes_od.get(c["debut"])
        if g is None or t is None:
            continue
        lendemain = (date.fromisoformat(c["fin"]) + timedelta(days=1)).isoformat()
        tva = taxes.tva_energie(date.fromisoformat(c["debut"]), config_taxes)
        corrigee = c["taxes_kwh"]

        def recalculer(grille: dict, tax: float) -> dict:
            r = copy.deepcopy(grille)
            for p in r["puissances"].values():
                p["prix_ttc"] = {per: taxes.kwh_ttc(v, tax, tva) for per, v in p["prix_ht"].items()}
            r.pop("prix_ttc", None)
            r["ttc_estime"] = True
            if r.get("statut") == "confirme":
                r["statut"] = "en_vigueur"
            return _prix_communs(r)

        r1 = recalculer(g, corrigee)
        r1["correction_ttc"] = {"taxes_kwh": corrigee, "motif": c["motif"], "sources": c["sources"]}
        out[out.index(g)] = r1
        if not any(x["date_debut"] == lendemain for x in out):
            r2 = recalculer(g, t["valeur"])
            r2.pop("correction_ttc", None)
            r2["date_debut"], r2["date_fin"] = lendemain, None
            r2["revision_ttc"] = {"date": lendemain, "motifs": [
                f"taxes au kWh (CSPE + TCFE) au {lendemain} : {t['valeur']} €/kWh, d'après l'open data CRE du {c['debut']}"
            ]}
            out.append(r2)
    return sorted(out, key=lambda x: x["date_debut"])


TOL_ABONNEMENT = 0.011  # €/an : arrondi de la CTA, qui diffère parfois d'un centime entre EDF, la CRE et le calcul


def _revisions_abonnement(option: str, grilles: list[dict], conf: dict) -> list[dict]:
    """Abonnement TTC révisé quand le TURPE change sans nouveau barème (2014), ou quand l'open
    data garde la CTA d'un TURPE précédent (HP/HC aux 1er août 2015 et 2016).

    Pour chaque période de config/revisions_abonnement.json après la première, la grille
    en cours à sa date de début voit son abonnement TTC recalculé avec la CTA de ce TURPE
    (``taxes.abonnement_ttc_turpe``) : sur place si elle commence ce jour-là (grille open
    data CRE ou révision de janvier, qui gardaient la CTA précédente), sinon dans une
    nouvelle période (``revision_ttc``). Les révisions de janvier qui la suivent sur le même
    barème sont corrigées aussi. Toutes portent ``revision_abonnement`` et
    ``ttc_estime: true`` ; une grille ``confirme`` passe en ``en_vigueur``. Rien si
    l'abonnement est déjà le bon, à un centime près.
    """
    if not conf or option not in conf.get("options", []):
        return grilles
    out = list(grilles)
    for per in conf["periodes"][1:]:
        d = per["debut"]
        avant = [g for g in out if g["date_debut"] <= d]
        if not avant:
            continue
        g = max(avant, key=lambda g: g["date_debut"])
        nouveaux = {
            k: taxes.abonnement_ttc_turpe(option, int(k), p["abonnement_ht"], per, conf)
            for k, p in g["puissances"].items()
            if p.get("abonnement_ht") is not None and p.get("abonnement_ttc") is not None
        }
        # À un centime près, l'abonnement publié est déjà le bon (grille EDF, open data qui
        # arrondit la CTA autrement, grille relue hors ligne) : on le garde.
        if all(abs(g["puissances"][k]["abonnement_ttc"] - v) <= TOL_ABONNEMENT for k, v in nouveaux.items()):
            continue
        motif = (
            f"abonnement TTC au {d} : CTA {conf['cta_taux']:.2%} de la part fixe du nouveau TURPE "
            f"({per['source']})"
        )
        if g["date_debut"] == d:
            cibles = [g]
        else:
            r = copy.deepcopy(g)
            r["date_debut"], r["date_fin"] = d, None
            r["revision_ttc"] = {"date": d, "motifs": [motif]}
            out.append(r)
            cibles = [r]
        # Les révisions de janvier qui suivent (même barème) ont copié l'ancien abonnement.
        for g2 in sorted(out, key=lambda x: x["date_debut"]):
            if g2["date_debut"] <= d:
                continue
            if "revision_ttc" not in g2 or any(
                g2["puissances"].get(k, {}).get("abonnement_ht") != g["puissances"][k]["abonnement_ht"] for k in nouveaux
            ):
                break
            cibles.append(g2)
        for c in cibles:
            r = copy.deepcopy(c)  # les puissances sont partagées avec l'open data lue
            out[next(i for i, x in enumerate(out) if x is c)] = r
            for k, v in nouveaux.items():
                r["puissances"][k]["abonnement_ttc"] = v
            r["ttc_estime"] = True
            if r["statut"] == "confirme":
                r["statut"] = "en_vigueur"
            r["revision_abonnement"] = {"date": d, "motif": motif, "sources": [per["url"]]}
    return sorted(out, key=lambda g: g["date_debut"])


def construire_historique(
    opendata: dict | None,
    ancien: dict | None,
    validees: dict[str, dict[str, dict]],
    aujourd_hui: date,
    dates_connues: dict[str, set[str]] | None = None,
    config_taxes: dict | None = None,
    taxes_od: dict[str, dict] | None = None,
    revisions_abonnement: dict | None = None,
) -> dict:
    """Toutes les grilles entrées en vigueur, par option, de la plus ancienne à l'actuelle.

    - ``opendata`` : ``{option: {"url", "grilles"}}`` lu dans l'open data CRE ce passage
      (None si non téléchargé : on reprend alors la partie open data de ``ancien``).
    - ``validees`` : grilles recoupées du registre, qui complètent l'open data : après sa
      dernière grille (publiée ≈ 4 semaines après la date d'effet), avant sa première (Tempo
      2012-2016, d'après l'arrêté de 2012, Jour Tempo et les grilles EDF archivées), et l'EJP, qui n'y est pas.
    - ``dates_connues`` : toutes les dates d'effet du registre, même celles dont la grille
      est rejetée : une grille rejetée clôt quand même la précédente (on laisse un trou
      plutôt que de prolonger à tort l'ancienne grille).
    - ``config_taxes`` : une taxe qui change en cours de grille (TURPE de l'EJP au 1er
      novembre 2024, par exemple) ouvre une période révisée, au TTC recalculé
      (``taxes.reviser_ttc``, ``ttc_estime: true``, ``revision_ttc``).
    - ``taxes_od`` : taxes au kWh d'avant 2023 par date (``reconcile.taxes_kwh_opendata``) :
      période révisée au 1er janvier quand elles changent (``_revisions_janvier``).
    - ``revisions_abonnement`` : TURPE changé sans nouveau barème (2014), abonnement TTC
      révisé (``_revisions_abonnement``, config/revisions_abonnement.json).
    """
    options: dict[str, dict] = {}
    for option, opt in OPTIONS.items():
        if opendata and option in opendata:
            url = opendata[option]["url"]
            od = [
                _prix_communs({
                    **g, "ttc_estime": "correction_ttc" in g,
                    # TTC corrigé : HT de l'open data, TTC d'après la grille EDF (cf. README, statuts)
                    "statut": "en_vigueur" if "correction_ttc" in g else "confirme",
                    "sources": [{"type": "cre_opendata", "url": url}],
                })
                for g in opendata[option]["grilles"]
            ]
        else:
            precedent = ((ancien or {}).get("options") or {}).get(option, {}).get("grilles", [])
            od = [
                g for g in precedent
                if [s["type"] for s in g.get("sources", [])] == ["cre_opendata"] and "revision_ttc" not in g
            ]
        premier, dernier = (od[0]["date_debut"], od[-1]["date_debut"]) if od else ("", "")
        hors_od = lambda d: (dernier < d or d < premier) and d <= aujourd_hui.isoformat()  # noqa: E731
        retenues = {d: g for d, g in validees.get(option, {}).items() if hors_od(d)}
        bornes = set(retenues) | set((dates_connues or {}).get(option, ()))
        suite = [
            _grille_historique(debut, g)
            for d, g in sorted(retenues.items())
            for debut, g in _revisions(d, g, bornes, aujourd_hui, config_taxes)
        ]
        grilles = sorted((dict(g) for g in od + suite), key=lambda g: g["date_debut"])
        if taxes_od and config_taxes:
            grilles = _revisions_janvier(grilles, taxes_od, config_taxes)
            grilles = _corrections_taxes_kwh(grilles, taxes_od, config_taxes)
        grilles = _revisions_abonnement(option, grilles, revisions_abonnement or {})
        debuts = sorted({g["date_debut"] for g in grilles} | {
            d for d in (dates_connues or {}).get(option, ()) if hors_od(d)
        })
        for g in grilles:  # la date d'effet suivante clôt la grille
            suivante = next((d for d in debuts if d > g["date_debut"]), None)
            if suivante and (g["date_fin"] is None or g["date_fin"] >= suivante):
                g["date_fin"] = (date.fromisoformat(suivante) - timedelta(days=1)).isoformat()
        options[option] = {"libelle": opt.libelle, "periodes": list(opt.periodes), "grilles": grilles}
    return {
        "unites": {"prix": "EUR/kWh", "abonnement_ht": "EUR/an", "abonnement_ttc": "EUR/an"},
        "note": "date_fin = dernier jour d'application (inclus), null pour la grille en vigueur. "
        "TTC tel que publié par la CRE avec les taxes de l'époque (CSPE, TCFE, CTA, TVA), "
        "ou calculé si ttc_estime vaut true. Une période sans grille est une grille non publiée "
        "(rejetée par les contrôles). Une taxe changée en cours de grille ouvre une période au TTC "
        "recalculé (revision_ttc). Pas d'historique EJP dans l'open data CRE, ni de Tempo avant août 2016.",
        "options": options,
    }


def _stable_write(path: Path, data: dict, horodatage: str) -> bool:
    """Écrit le fichier si le contenu (hors horodatage) a changé. Renvoie True si écrit."""
    ancien = None
    if path.exists():
        try:
            ancien = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            ancien = None
    if ancien is not None:
        a = dict(ancien)
        a.pop("mis_a_jour_le", None)
        if a == data:
            return False
    path.write_text(
        json.dumps({**data, "mis_a_jour_le": horodatage}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return True


def publier(
    docs: Path,
    registre: dict,
    config_taxes: dict,
    aujourd_hui: date,
    alertes_jorf: list[dict],
    maintenant: datetime | None = None,
    historique_opendata: dict | None = None,
    revisions_reportees: set[date] | None = None,
) -> dict:
    """Écrit docs/<option>.json, docs/tarifs.json, docs/historique.json et docs/etat.json.

    Une option bloquée garde son fichier précédent (rien de nouveau n'est publié).
    Renvoie l'état : {option: {"publication", "problemes", "remarques", "revision_manquante"}}.
    """
    reportees = charger_revisions_reportees() if revisions_reportees is None else revisions_reportees
    horodatage = (maintenant or datetime.now(timezone.utc)).replace(microsecond=0).isoformat()
    docs.mkdir(parents=True, exist_ok=True)
    etat: dict[str, dict] = {}
    blocs: dict[str, dict] = {}
    for option in OPTIONS:
        bloc, pb, rem = evaluer_option(option, registre, config_taxes, aujourd_hui, alertes_jorf)
        f = docs / f"{option}.json"
        if bloc is None:
            etat[option] = {"publication": "bloquee", "problemes": pb, "remarques": rem}
            if f.exists():  # on republie l'ancien contenu tel quel dans tarifs.json
                ancien = json.loads(f.read_text(encoding="utf-8"))
                ancien.pop("mis_a_jour_le", None)
                ancien.pop("schema_version", None)
                ancien.pop("avertissement", None)
                blocs[option] = ancien
            continue
        etat[option] = {"publication": "ok", "problemes": [], "remarques": rem}
        blocs[option] = bloc
        _stable_write(f, {"schema_version": SCHEMA_VERSION, "avertissement": AVERTISSEMENT, **bloc}, horodatage)

    for option in OPTIONS:
        manquante = calendrier.revision_manquante(registre, option, aujourd_hui, reportees)
        etat[option]["revision_manquante"] = manquante.isoformat() if manquante else None

    _stable_write(
        docs / "tarifs.json",
        {"schema_version": SCHEMA_VERSION, "avertissement": AVERTISSEMENT, "options": blocs},
        horodatage,
    )
    f_hist = docs / "historique.json"
    try:
        ancien_hist = json.loads(f_hist.read_text(encoding="utf-8")) if f_hist.exists() else None
    except json.JSONDecodeError:
        ancien_hist = None
    validees = {o: grilles_validees(o, registre, config_taxes, aujourd_hui, alertes_jorf)[0] for o in OPTIONS}
    _stable_write(
        f_hist,
        {
            "schema_version": SCHEMA_VERSION,
            "avertissement": AVERTISSEMENT,
            **construire_historique(
                historique_opendata, ancien_hist, validees, aujourd_hui,
                {o: set(registre.get("grilles", {}).get(o, {})) for o in OPTIONS},
                config_taxes,
                registre.get("taxes_kwh_opendata"),
                taxes.charger_revisions_abonnement(),
            ),
        },
        horodatage,
    )
    _stable_write(
        docs / "etat.json",
        {
            "schema_version": SCHEMA_VERSION,
            "options": etat,
            "jorf_textes_signales": alertes_jorf[-20:],
        },
        horodatage,
    )
    return etat


def preparer_site(docs: Path, site: Path, sources_en_echec: list[str], maintenant: datetime | None = None) -> None:
    """Copie docs/ dans site/ (déployé sur GitHub Pages) et ajoute le signe de vie à site/etat.json.

    docs/etat.json, versionné, ne change qu'avec son contenu ; la copie publiée porte en plus
    derniere_verification (date de ce passage réussi) et sources_en_echec, sans commit.
    """
    horodatage = (maintenant or datetime.now(timezone.utc)).replace(microsecond=0).isoformat()
    if site.exists():
        shutil.rmtree(site)
    shutil.copytree(docs, site)
    f = site / "etat.json"
    etat = json.loads(f.read_text(encoding="utf-8"))
    etat["derniere_verification"] = horodatage
    etat["sources_en_echec"] = sorted(set(sources_en_echec))
    f.write_text(json.dumps(etat, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

