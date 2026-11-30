"""
Service métier POS bar/restaurant.

Règles fondamentales (non négociables) :
  - Stock = valeur calculée (somme des mouvements signés), jamais stocké
  - Prix historisés : toujours le prix en vigueur à la date de la transaction
  - COGS via coût moyen pondéré (CMUP) sur les achats
  - encaisser_vente() est une transaction atomique avec rollback sur erreur
"""
from __future__ import annotations

from datetime import date as date_type
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import func, case
from sqlalchemy.orm import Session

from models import (
    BarProduit, BarPrixHistorique, BarAchat, BarMouvementStock,
    BarVente, BarLigneVente, BarCredit, BarRemboursement,
    BarCommande, BarLigneCommande,
    CuisinePlat, CuisineVente, CuisineLigneVente,
    Client, BarSessionCaisse,
)
from tz_utils import today_haiti, bounds_haiti

# Lieux valides pour le Bar (sessions de caisse ET, depuis peu, ajustements
# de stock manuels) — source unique, importée par caisse_routes.py et
# pos_routes.py pour ne jamais dupliquer cet ensemble.
LIEUX_VALIDES = {"DEVANT", "PISCINE"}

# Depuis la v27, la Piscine est un DÉPARTEMENT à part entière (menu, caisse,
# ventes, dépenses, analyses), séparé du Bar. Les deux partagent les mêmes
# tables bar_* ; le département est porté par la colonne `lieu` :
#   DEVANT  → département Bar (« Bar Devant »)
#   PISCINE → département Piscine
# Une ligne sans lieu (NULL : historique d'avant la séparation, achat ou
# vente sans session) appartient au Bar — jamais à la Piscine, pour que les
# chiffres de la Piscine ne contiennent que ce qui lui a été attribué.
DEPARTEMENT_LIBELLE = {"DEVANT": "Bar Devant", "PISCINE": "Bar Piscine"}


def normaliser_lieu(lieu: str | None) -> str | None:
    """'devant'/'PISCINE'/... → 'DEVANT'/'PISCINE' ; vide → None (tous
    départements). Lève ValueError sur une valeur inconnue."""
    if lieu is None:
        return None
    lieu = str(lieu).strip().upper()
    if not lieu or lieu in ("TOUS", "ALL"):
        return None
    if lieu not in LIEUX_VALIDES:
        raise ValueError("lieu doit être DEVANT (Bar) ou PISCINE.")
    return lieu


def clause_lieu(colonne, lieu: str | None):
    """Condition SQL « appartient au département `lieu` » (None = aucune)."""
    from sqlalchemy import or_
    if lieu is None:
        return None
    if lieu == "PISCINE":
        return colonne == "PISCINE"
    return or_(colonne == "DEVANT", colonne.is_(None))


def filtrer_lieu(query, colonne, lieu: str | None):
    """Applique clause_lieu à une requête (inchangée si lieu est None)."""
    c = clause_lieu(colonne, lieu)
    return query.filter(c) if c is not None else query


def cash_vente(v) -> tuple[float, float]:
    """(gourdes, dollars) réellement encaissés à la vente — une vente payée
    en dollars n'entre jamais dans le cash en gourdes."""
    if v.mode_paiement not in ("CASH", "MIXTE"):
        return 0.0, 0.0
    if getattr(v, "devise", "HTG") == "USD":
        usd = v.montant_devise
        if usd is None and v.taux_change:
            usd = _dec(v.montant_paye) / _dec(v.taux_change)
        return 0.0, float(_dec(usd))
    return float(_dec(v.montant_paye)), 0.0


def lieu_de(valeur: str | None) -> str:
    """Département effectif d'une ligne : NULL → DEVANT (Bar)."""
    return valeur if valeur in LIEUX_VALIDES else "DEVANT"


# ──────────────────────────────────────────────────────────────────
# Helpers de calcul
# ──────────────────────────────────────────────────────────────────

def session_bar_en_cours(caissier_id: int, db: Session) -> BarSessionCaisse | None:
    """Session de caisse Bar EN_COURS de ce caissier, QUEL QUE SOIT son jour
    d'ouverture. Une session ne se ferme qu'à sa soumission : filtrer sur la
    date du jour la rendait invisible à minuit (ventes de nuit sans session ni
    bar, nouvelle session forcée, ancienne jamais soumise). S'il en existe
    plusieurs (anomalie héritée de ce bug), on retient la plus récente."""
    return (
        db.query(BarSessionCaisse)
        .filter_by(caissier_id=caissier_id, statut="EN_COURS")
        .order_by(BarSessionCaisse.id.desc())
        .first()
    )


def lieu_bar_caissiere(utilisateur_id: int | None, db: Session) -> str | None:
    """Bar (DEVANT / PISCINE) choisi par une CAISSIÈRE à l'ouverture de sa
    session EN_COURS — None si l'utilisateur n'est pas une caissière (manager,
    PDG, admin gardent la vue des deux bars) ou n'a pas de session ouverte.

    Règle de division : l'employé connecté au Bar Devant travaille pour le
    Bar Devant, connecté au Bar Piscine pour le Bar Piscine — ses ventes,
    commandes, dépenses et toutes ses pages suivent ce bar, quel que soit
    l'écran du menu par lequel il est passé."""
    if not utilisateur_id:
        return None
    from models import Utilisateur, Employe
    u = db.get(Utilisateur, utilisateur_id)
    if not u or u.role in ("admin", "pdg"):
        return None
    perms = (u.role_obj.permissions or {}) if u.role_obj else {}
    if perms.get("admin"):
        return None
    role_nom = ((u.role_obj.nom if u.role_obj else None) or u.poste or "").strip().lower()
    if not role_nom.startswith("caissi"):
        return None
    emp = db.query(Employe).filter_by(utilisateur_id=u.id, actif=True).first()
    if not emp:
        return None
    s = session_bar_en_cours(emp.id, db)
    if not s or s.lieu not in LIEUX_VALIDES or session_ancienne(s):
        return None
    return s.lieu


# Une session EN_COURS ouverte depuis plus longtemps que ça (jour précédent,
# jamais soumise) n'impose plus son bar : l'employé doit la soumettre puis
# démarrer au bar où il travaille aujourd'hui. Le service de nuit (22 h → 2 h)
# reste bien en dessous.
SESSION_MAX_HEURES = 16


def session_ancienne(s) -> bool:
    from datetime import datetime, timezone, timedelta
    if s is None or s.created_at is None:
        return False
    ouverte = s.created_at if s.created_at.tzinfo else s.created_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - ouverte > timedelta(hours=SESSION_MAX_HEURES)


def _dec(v) -> Decimal:
    """Conversion sûre en Decimal."""
    return Decimal(str(v)) if v is not None else Decimal("0")


def stock_courant(produit_id: int, db: Session, lieu: str | None = None) -> Decimal:
    """Stock courant = somme algébrique de tous les mouvements (quantité signée).

    `lieu` restreint aux mouvements de ce lieu uniquement (utilisé pour
    l'ajustement/réinitialisation par lieu) ; par défaut (None), comportement
    inchangé : somme sur tous les mouvements des bars, quel que soit leur
    lieu — SAUF le Dépôt central (lieu 'DEPOT'), qui n'est pas du stock bar :
    il se demande explicitement avec lieu='DEPOT'."""
    q = db.query(func.sum(BarMouvementStock.quantite)).filter(
        BarMouvementStock.produit_id == produit_id
    )
    q = q.filter(BarMouvementStock.lieu == lieu) if lieu is not None else q.filter(_hors_depot())
    return _dec(q.scalar())


def _hors_depot():
    """Mouvements des bars (lieu NULL, DEVANT, PISCINE) — sans le Dépôt central."""
    from sqlalchemy import or_
    return or_(BarMouvementStock.lieu.is_(None), BarMouvementStock.lieu != "DEPOT")


def stock_tous_produits(db: Session, lieu: str | None = None) -> dict[int, Decimal]:
    """Stock courant de tous les produits actifs en une seule requête.

    `lieu` restreint aux mouvements de ce lieu ; None = comportement
    inchangé (pool global, tous lieux confondus)."""
    q = db.query(BarMouvementStock.produit_id, func.sum(BarMouvementStock.quantite))
    q = q.filter(BarMouvementStock.lieu == lieu) if lieu is not None else q.filter(_hors_depot())
    rows = q.group_by(BarMouvementStock.produit_id).all()
    return {pid: _dec(total) for pid, total in rows}


def stock_par_lieu_tous_produits(db: Session) -> dict[int, dict[str, Decimal]]:
    """Pour chaque produit : {'devant': x, 'piscine': y, 'total': z}, en une
    seule requête (agrégation conditionnelle, pas de N+1). Les mouvements
    sans lieu (achats, ventes hors session, historique pré-fonctionnalité)
    ne comptent que dans 'total' — ils restent dans le pool commun, jamais
    attribués à un des deux bars."""
    rows = (
        db.query(
            BarMouvementStock.produit_id,
            func.sum(case((BarMouvementStock.lieu == "DEVANT", BarMouvementStock.quantite), else_=0)),
            func.sum(case((BarMouvementStock.lieu == "PISCINE", BarMouvementStock.quantite), else_=0)),
            func.sum(case((BarMouvementStock.lieu == "DEPOT", 0), else_=BarMouvementStock.quantite)),
        )
        .group_by(BarMouvementStock.produit_id)
        .all()
    )
    return {
        pid: {"devant": _dec(d), "piscine": _dec(p), "total": _dec(t)}
        for pid, d, p, t in rows
    }


def prix_actif(produit_id: int, db: Session) -> Decimal | None:
    """Prix de vente actif (date_fin IS NULL) pour un produit donné."""
    row = (
        db.query(BarPrixHistorique)
        .filter(
            BarPrixHistorique.produit_id == produit_id,
            BarPrixHistorique.date_fin.is_(None),
        )
        .order_by(BarPrixHistorique.date_debut.desc())
        .first()
    )
    return _dec(row.prix) if row else None


def cmup(produit_id: int, db: Session) -> Decimal:
    """
    Coût moyen pondéré (CMUP) basé sur les achats CONFIRMÉS uniquement.
    Retourne 0 si aucun achat confirmé.
    """
    achats = (
        db.query(BarAchat)
        .filter(
            BarAchat.produit_id == produit_id,
            BarAchat.quantite > 0,
            BarAchat.statut == 'CONFIRME',
        )
        .all()
    )
    total_qte     = sum(_dec(a.quantite) for a in achats)
    total_montant = sum(_dec(a.quantite) * _dec(a.prix_achat_unitaire) for a in achats)
    # Achats réceptionnés au Dépôt central (v28) : même coût moyen.
    for q, m in _achats_depot(db, produit_id).values():
        total_qte += q
        total_montant += m
    if total_qte == 0:
        return Decimal("0")
    return (total_montant / total_qte).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _achats_depot(db: Session, produit_id: int | None = None) -> dict[int, tuple[Decimal, Decimal]]:
    """{produit_id: (quantité reçue, montant)} des achats réceptionnés au dépôt."""
    from models import DepotAchat, DepotAchatLigne
    q = (db.query(DepotAchatLigne.produit_id,
                  func.sum(DepotAchatLigne.quantite_recue),
                  func.sum(DepotAchatLigne.quantite_recue * DepotAchatLigne.prix_achat))
         .join(DepotAchat, DepotAchatLigne.achat_id == DepotAchat.id)
         .filter(DepotAchat.statut == "RECEPTIONNE", DepotAchatLigne.quantite_recue > 0))
    if produit_id is not None:
        q = q.filter(DepotAchatLigne.produit_id == produit_id)
    return {pid: (_dec(qt), _dec(mt)) for pid, qt, mt in q.group_by(DepotAchatLigne.produit_id).all()}


def cmup_batch(db: Session) -> dict[int, Decimal]:
    """CMUP de tous les produits bar en une seule requête GROUP BY (évite N+1)."""
    rows = (
        db.query(
            BarAchat.produit_id,
            func.sum(BarAchat.quantite * BarAchat.prix_achat_unitaire),
            func.sum(BarAchat.quantite),
        )
        .filter(
            BarAchat.produit_id.isnot(None),
            BarAchat.quantite > 0,
            BarAchat.statut == 'CONFIRME',
        )
        .group_by(BarAchat.produit_id)
        .all()
    )
    cumul: dict[int, list[Decimal]] = {pid: [_dec(m), _dec(q)] for pid, m, q in rows}
    for pid, (q, m) in _achats_depot(db).items():
        c = cumul.setdefault(pid, [Decimal("0"), Decimal("0")])
        c[0] += m
        c[1] += q
    result: dict[int, Decimal] = {}
    for pid, (total_montant, total_qte) in cumul.items():
        if total_qte > 0:
            result[pid] = (total_montant / total_qte).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        else:
            result[pid] = Decimal("0")
    return result


def prix_actif_batch(db: Session) -> dict[int, Decimal]:
    """Prix de vente actif (date_fin IS NULL) de tous les produits en une requête."""
    rows = (
        db.query(BarPrixHistorique)
        .filter(BarPrixHistorique.date_fin.is_(None))
        .order_by(BarPrixHistorique.produit_id, BarPrixHistorique.date_debut.desc())
        .all()
    )
    result: dict[int, Decimal] = {}
    for r in rows:
        if r.produit_id not in result:
            result[r.produit_id] = _dec(r.prix)
    return result


def generer_numero_ticket(db: Session) -> str:
    """Génère un numéro de ticket bar unique — SELECT FOR UPDATE évite la race condition."""
    today  = today_haiti().strftime("%Y%m%d")
    prefix = f"TK{today}"
    last = (
        db.query(BarVente.numero_ticket)
        .filter(BarVente.numero_ticket.like(f"{prefix}%"))
        .with_for_update()
        .order_by(BarVente.numero_ticket.desc())
        .first()
    )
    seq = int(last.numero_ticket[len(prefix):]) + 1 if last else 1
    return f"{prefix}{str(seq).zfill(4)}"


def _generer_ticket_cuisine(db: Session) -> str:
    """Génère un numéro de ticket cuisine unique — SELECT FOR UPDATE évite la race condition."""
    today  = today_haiti().strftime("%Y%m%d")
    prefix = f"CK{today}"
    last = (
        db.query(CuisineVente.numero_ticket)
        .filter(CuisineVente.numero_ticket.like(f"{prefix}%"))
        .with_for_update()
        .order_by(CuisineVente.numero_ticket.desc())
        .first()
    )
    seq = int(last.numero_ticket[len(prefix):]) + 1 if last else 1
    return f"{prefix}{str(seq).zfill(4)}"


# ──────────────────────────────────────────────────────────────────
# Transaction d'encaissement
# ──────────────────────────────────────────────────────────────────

def encaisser_vente(data: dict, db: Session, utilisateur_id: int | None = None) -> BarVente:
    """
    Encaisse une vente de façon atomique.

    Étapes :
      1. Valider stock et prix pour chaque ligne
      2. Créer BarVente + BarLigneVente (prix historisé)
      3. Créer BarMouvementStock SORTIE_VENTE pour chaque ligne
      4. Créer BarCredit si mode CREDIT ou montant_restant > 0

    Lève ValueError en cas d'anomalie bloquante (stock négatif, prix absent).
    Le rollback est géré par l'appelant (route FastAPI).
    """
    lignes_input = data.get("lignes", [])
    if not lignes_input:
        raise ValueError("La vente doit comporter au moins une ligne.")

    # Résolu avant la boucle (pas juste avant la création de BarVente plus
    # bas) pour pouvoir refuser toute ligne dont le produit appartient
    # exclusivement à l'autre bar que celui de la session — sans ce
    # contrôle, un produit_id du mauvais catalogue passé au serveur (pour
    # n'importe quelle raison, y compris hors UI normale) serait vendu et
    # son mouvement de stock hériterait quand même du lieu de la session,
    # mélangeant silencieusement les deux catalogues.
    session_id = None
    lieu_vente = None
    caissier_id = data.get("caissier_id")
    if caissier_id:
        session_en_cours = session_bar_en_cours(caissier_id, db)
        session_id = session_en_cours.id if session_en_cours else None
        lieu_vente = session_en_cours.lieu if session_en_cours else None
    # Sans session (ex. administrateur qui encaisse lui-même), le département
    # vient de l'écran utilisé (Caisse Bar ou Caisse Piscine). La session,
    # quand elle existe, fait toujours foi.
    if lieu_vente is None and data.get("lieu"):
        lieu_vente = normaliser_lieu(data.get("lieu"))
    # Aucune vente sans bar : ni session ni écran (ex. Tables, appel direct)
    # → Bar Devant, le bar principal. Ainsi chaque vente, et sa sortie de
    # stock, appartient toujours à Bar Devant ou à Bar Piscine.
    if lieu_vente is None:
        lieu_vente = "DEVANT"

    lignes_traitees = []
    erreurs = []

    for l in lignes_input:
        qte = _dec(l["quantite"])

        # ── Ligne Plat Cuisine (vendu via bar) ───────────────────────
        if l.get("cuisine_plat_id"):
            cid = int(l["cuisine_plat_id"])
            plat = db.query(CuisinePlat).filter_by(id=cid, actif=True).first()
            if not plat:
                erreurs.append(f"Plat cuisine #{cid} introuvable ou inactif.")
                continue
            prix = _dec(l.get("prix_unitaire") or plat.prix_vente)
            sous_total = (qte * prix).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            lignes_traitees.append({
                "cuisine_plat_id": cid,
                "produit_id":      None,
                "produit_nom":     plat.nom,
                "quantite":        qte,
                "prix":            prix,
                "sous_total":      sous_total,
            })
            continue

        # ── Ligne Produit Bar (logique habituelle) ────────────────────
        pid = int(l["produit_id"])

        produit = db.query(BarProduit).filter_by(id=pid, actif=True).first()
        if not produit:
            erreurs.append(f"Produit #{pid} introuvable ou inactif.")
            continue

        if produit.lieu and lieu_vente and produit.lieu != lieu_vente:
            erreurs.append(
                f"« {produit.nom} » appartient au catalogue "
                f"{'Bar Devant' if produit.lieu == 'DEVANT' else 'Bar Piscine'} — "
                f"impossible de le vendre depuis une session "
                f"{'Bar Devant' if lieu_vente == 'DEVANT' else 'Bar Piscine'}."
            )
            continue

        prix = prix_actif(pid, db)
        if prix is None:
            erreurs.append(f"Aucun prix défini pour « {produit.nom} ».")
            continue

        # Scopé au lieu de la session qui vend — sans quoi un produit partagé
        # (la grande majorité, lieu=NULL, voir 006d3d1) validerait contre le
        # pool combiné des deux bars au lieu du stock réellement disponible
        # CE bar-ci : Piscine pourrait survendre en s'appuyant sur du stock
        # que Devant a reçu, et inversement (même bug déjà corrigé pour
        # l'affichage — voir 391e515 — mais pas pour la validation ici).
        stk = stock_courant(pid, db, lieu=lieu_vente)
        if stk < qte:
            erreurs.append(
                f"Stock insuffisant pour « {produit.nom} » "
                f"(disponible : {float(stk):.3f}, demandé : {float(qte):.3f})."
            )
            continue

        sous_total = (qte * prix).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        lignes_traitees.append({
            "cuisine_plat_id": None,
            "produit_id":      pid,
            "produit_nom":     produit.nom,
            "quantite":        qte,
            "prix":            prix,
            "sous_total":      sous_total,
        })

    if erreurs:
        raise ValueError("; ".join(erreurs))

    montant_total = sum(l["sous_total"] for l in lignes_traitees)

    _MODES_VALIDES = {"CASH", "CREDIT", "MIXTE"}
    mode = data.get("mode_paiement", "CASH").upper()
    if mode not in _MODES_VALIDES:
        raise ValueError(f"mode_paiement invalide : '{mode}'. Valeurs acceptées : {sorted(_MODES_VALIDES)}")

    # ── Éligibilité crédit — seul un admin peut marquer un client
    # NON_ELIGIBLE (voir PUT /pos/clients/{id}/statut). Résolution par
    # client_id (fiable) sinon par nom exact (compat anciens flux). ──
    client = None
    client_id_in = data.get("client_id")
    if client_id_in:
        client = db.query(Client).filter_by(id=client_id_in).first()
    if not client and data.get("client_nom"):
        client = (
            db.query(Client)
            .filter(func.lower(Client.nom) == data["client_nom"].strip().lower())
            .first()
        )
    if mode == "CREDIT":
        # Un client doit être explicitement sélectionné dans le répertoire
        # (ou ajouté via le bouton +) avant toute vente à crédit — un nom
        # simplement tapé sans correspondance dans clients ne suffit plus,
        # pour éviter les variations d'orthographe qui cassent le suivi.
        if not client:
            raise ValueError(
                "Sélectionnez un client dans le répertoire (ou ajoutez-le) avant "
                "de valider une vente à crédit."
            )
        if client.statut_credit == "NON_ELIGIBLE":
            raise ValueError(
                f"Client « {client.nom} » non éligible au crédit — vente à crédit refusée."
            )

    raw_paye = data.get("montant_paye")
    if raw_paye is None:
        # CASH sans montant explicite → client paie l'intégralité
        # CREDIT → aucun paiement immédiat
        montant_paye = montant_total if mode == "CASH" else Decimal("0")
    else:
        montant_paye = _dec(raw_paye)

    montant_restant = (montant_total - montant_paye).quantize(Decimal("0.01"))
    if montant_restant < 0:
        montant_restant = Decimal("0")

    statut = "CREDIT_EN_COURS" if montant_restant > 0 else "PAYEE"

    # Devise reçue : en dollars, le client remet l'équivalent du montant payé
    # au taux du jour (montant_paye reste en gourdes pour la comptabilité).
    import devise as dv
    dev, taux = dv.valider_devise(data.get("devise"), data.get("taux_change"), db) \
        if montant_paye > 0 else ("HTG", None)
    montant_devise = dv.en_dollars(montant_paye, taux) if dev == "USD" else montant_paye

    # session_id/lieu_vente résolus plus haut, avant la boucle des lignes
    # (voir le contrôle de cohérence lieu juste au-dessus) — rattache la
    # vente à la session de caisse EN_COURS du caissier (s'il en a une),
    # indispensable pour distinguer les ventes de sessions successives du
    # même caissier le même jour (voir _ventes_session dans
    # caisse_routes.py, qui sinon confondrait les rapports de deux sessions).

    # Créer la vente
    vente = BarVente(
        numero_ticket   = generer_numero_ticket(db),
        caissier_id     = caissier_id,
        session_id      = session_id,
        montant_total   = montant_total,
        mode_paiement   = mode,
        statut          = statut,
        client_nom      = data.get("client_nom"),
        client_id       = client.id if client else None,
        montant_paye    = montant_paye,
        montant_restant = montant_restant,
        lieu            = lieu_vente,
        devise          = dev,
        montant_devise  = montant_devise,
        taux_change     = taux,
    )
    db.add(vente)
    db.flush()   # obtenir l'ID avant les lignes

    for l in lignes_traitees:
        db.add(BarLigneVente(
            vente_id               = vente.id,
            produit_id             = l["produit_id"],
            cuisine_plat_id        = l["cuisine_plat_id"],
            quantite               = l["quantite"],
            prix_unitaire_applique = l["prix"],
            sous_total             = l["sous_total"],
        ))
        # Mouvement stock uniquement pour les produits bar (pas les plats cuisine)
        if l["produit_id"]:
            db.add(BarMouvementStock(
                produit_id         = l["produit_id"],
                type_mouvement     = "SORTIE_VENTE",
                quantite           = -l["quantite"],
                motif              = f"Vente ticket {vente.numero_ticket}",
                reference_vente_id = vente.id,
                lieu               = lieu_vente,
                utilisateur_id     = utilisateur_id,
            ))

    # ── CuisineVente automatique pour les plats cuisine vendus via bar ──
    lignes_cuisine = [l for l in lignes_traitees if l["cuisine_plat_id"]]
    if lignes_cuisine:
        total_cuisine = sum(l["sous_total"] for l in lignes_cuisine)
        cv = CuisineVente(
            numero_ticket = _generer_ticket_cuisine(db),
            total         = total_cuisine,
            mode_paiement = "CASH" if mode in ("CASH", "MIXTE") else "CREDIT",
            client_nom    = data.get("client_nom"),
            notes         = f"Via Bar — {vente.numero_ticket}",
            statut        = "VALIDEE",
        )
        db.add(cv)
        db.flush()
        for l in lignes_cuisine:
            db.add(CuisineLigneVente(
                vente_id      = cv.id,
                plat_id       = l["cuisine_plat_id"],
                nom_plat      = l["produit_nom"],
                quantite      = int(l["quantite"]),
                prix_unitaire = l["prix"],
                sous_total    = l["sous_total"],
            ))

    if statut == "CREDIT_EN_COURS":
        db.add(BarCredit(
            vente_id          = vente.id,
            client_nom        = data.get("client_nom") or "Client inconnu",
            client_id         = client.id if client else None,
            client_contact    = data.get("client_contact"),
            client_nif        = data.get("client_nif"),
            montant_du        = montant_restant,
            montant_rembourse = Decimal("0"),
            solde             = montant_restant,
            date_echeance     = data.get("date_echeance"),
        ))

    db.commit()
    db.refresh(vente)
    return vente


def annuler_vente(vente_id: int, db: Session, utilisateur_id: int | None = None) -> BarVente:
    """
    Annule une vente et réinjecte le stock pour chaque ligne.
    Lève ValueError si la vente est déjà annulée ou inexistante.
    """
    vente = db.query(BarVente).filter_by(id=vente_id).first()
    if not vente:
        raise ValueError(f"Vente #{vente_id} introuvable.")
    if vente.statut == "ANNULEE":
        raise ValueError(f"Vente #{vente_id} déjà annulée.")

    vente.statut = "ANNULEE"

    for ligne in vente.lignes:
        if ligne.produit_id:   # plats cuisine n'ont pas de stock bar
            # Hérite le lieu du mouvement SORTIE_VENTE d'origine (pas de la
            # session courante, qui a pu changer/fermer depuis) — le stock
            # revient dans le même compartiment d'où il est sorti.
            mouv_origine = (
                db.query(BarMouvementStock)
                .filter_by(reference_vente_id=vente.id, produit_id=ligne.produit_id,
                           type_mouvement="SORTIE_VENTE")
                .first()
            )
            db.add(BarMouvementStock(
                produit_id         = ligne.produit_id,
                type_mouvement     = "ENTREE",
                quantite           = ligne.quantite,
                motif              = f"Annulation vente {vente.numero_ticket}",
                reference_vente_id = vente.id,
                lieu               = mouv_origine.lieu if mouv_origine else None,
                utilisateur_id     = utilisateur_id,
            ))

    # Annuler la CuisineVente liée (si des plats cuisine étaient dans ce ticket)
    cv_ref = f"Via Bar — {vente.numero_ticket}"
    cv = db.query(CuisineVente).filter(CuisineVente.notes == cv_ref).first()
    if cv and cv.statut != "ANNULEE":
        cv.statut = "ANNULEE"

    # Clore le crédit éventuel
    if vente.credit and vente.credit.statut != "SOLDE":
        vente.credit.statut = "SOLDE"
        vente.credit.solde  = Decimal("0")

    db.commit()
    db.refresh(vente)
    return vente


def encaisser_commande(commande_id: int, data: dict,
                       db: Session, utilisateur_id: int | None = None) -> BarVente:
    """
    Transforme une commande ouverte en vente encaissée.
    Les lignes de la commande deviennent les lignes de la vente.
    """
    commande = db.query(BarCommande).filter_by(id=commande_id).first()
    if not commande:
        raise ValueError(f"Commande #{commande_id} introuvable.")
    if commande.statut in ("ENCAISSEE", "ANNULEE"):
        raise ValueError(f"Commande #{commande_id} déjà {commande.statut.lower()}.")

    vente_data = {
        "lignes": [
            {"produit_id": l.produit_id, "quantite": float(l.quantite)}
            for l in commande.lignes
        ],
        # Le caissier qui encaisse prime sur celui (souvent absent) de
        # l'ouverture de table : la vente rejoint SA session, donc son bar et
        # son rapport de session. Avant, une table encaissée sans caissier
        # partait toujours au Bar Devant, hors de toute session.
        "caissier_id":    data.get("caissier_id") or commande.caissier_id,
        "lieu":           data.get("lieu"),
        "mode_paiement":  data.get("mode_paiement", "CASH"),
        "montant_paye":   data.get("montant_paye"),
        "client_nom":     data.get("client_nom") or commande.client,
        "client_id":      data.get("client_id"),
        "client_contact": data.get("client_contact"),
        "client_nif":     data.get("client_nif"),
        "date_echeance":  data.get("date_echeance"),
    }
    vente = encaisser_vente(vente_data, db, utilisateur_id)

    commande.statut = "ENCAISSEE"
    db.commit()
    return vente


# ──────────────────────────────────────────────────────────────────
# Détection d'anomalies bar
# ──────────────────────────────────────────────────────────────────

def detecter_anomalies_bar(date_cible: date_type, db: Session) -> list[dict]:
    """
    Détecte les anomalies spécifiques au module bar pour une date donnée.
    Retourne une liste de dicts au même format que les anomalies existantes.
    Utilise des requêtes batch pour éviter le N+1.
    """
    anomalies = []

    produits = db.query(BarProduit).filter_by(actif=True).all()
    stocks   = stock_tous_produits(db)
    prix_map = prix_actif_batch(db)

    # ── STOCK_NEGATIF_BAR & VENTE_SANS_PRIX & CONFIG_CAISSE_INVALIDE & DECALAGE ─
    for p in produits:
        stk  = stocks.get(p.id, Decimal("0"))
        prix = prix_map.get(p.id)

        if p.vendu_par_caisse and (not p.unites_par_caisse or p.unites_par_caisse < 1):
            anomalies.append({
                "type":        "CONFIG_CAISSE_INVALIDE",
                "gravite":     "erreur",
                "produit_id":  p.id,
                "produit_nom": p.nom,
                "date":        str(date_cible),
                "message": (
                    f"Produit « {p.nom} » marqué vendu_par_caisse mais unites_par_caisse "
                    f"est nul ou invalide ({p.unites_par_caisse}). Impossible de calculer le stock en caisses."
                ),
            })

        if stk < 0:
            anomalies.append({
                "type":         "STOCK_NEGATIF_BAR",
                "gravite":      "erreur",
                "produit_id":   p.id,
                "produit_nom":  p.nom,
                "date":         str(date_cible),
                "stock_courant": float(stk),
                "message": (
                    f"Stock négatif pour « {p.nom} » : {float(stk):.3f} unités. "
                    f"Vente enregistrée sans stock suffisant."
                ),
            })

        if prix is None:
            anomalies.append({
                "type":        "VENTE_SANS_PRIX",
                "gravite":     "avertissement",
                "produit_id":  p.id,
                "produit_nom": p.nom,
                "date":        str(date_cible),
                "message": f"Produit actif sans prix de vente défini : « {p.nom} ».",
            })

        if p.seuil_alerte_stock and stk <= _dec(p.seuil_alerte_stock):
            anomalies.append({
                "type":          "DECALAGE_STOCK_BAR",
                "gravite":       "avertissement",
                "produit_id":    p.id,
                "produit_nom":   p.nom,
                "date":          str(date_cible),
                "stock_courant": float(stk),
                "seuil_alerte":  float(p.seuil_alerte_stock),
                "message": (
                    f"Stock bas pour « {p.nom} » : {float(stk):.3f} unités "
                    f"(seuil d'alerte : {float(p.seuil_alerte_stock):.3f})."
                ),
            })

    # ── CREDIT_EN_RETARD ─────────────────────────────────────────
    credits_retard = (
        db.query(BarCredit)
        .filter(
            BarCredit.statut == "OUVERT",
            BarCredit.date_echeance.isnot(None),
            BarCredit.date_echeance < date_cible,
        )
        .all()
    )
    for c in credits_retard:
        anomalies.append({
            "type":          "CREDIT_EN_RETARD",
            "gravite":       "avertissement",
            "credit_id":     c.id,
            "client_nom":    c.client_nom,
            "date":          str(date_cible),
            "solde":         float(c.solde),
            "date_echeance": str(c.date_echeance),
            "message": (
                f"Crédit en retard pour {c.client_nom} : "
                f"{float(c.solde):.2f} G (échéance : {c.date_echeance})."
            ),
        })
        c.statut = "EN_RETARD"

    if credits_retard:
        db.commit()

    return anomalies


# ──────────────────────────────────────────────────────────────────
# Calcul de rentabilité
# ──────────────────────────────────────────────────────────────────

def stats_bar(date_debut: date_type, date_fin: date_type, db: Session, lieu: str | None = None) -> dict:
    """
    Calcule les statistiques de rentabilité pour une période donnée.
    CA, COGS (coût moyen pondéré), bénéfice, marges par produit.
    Uniquement des données réelles — jamais de valeurs fabriquées.
    `lieu` restreint au département (DEVANT = Bar, PISCINE = Piscine).
    """
    dt_debut, _         = bounds_haiti(date_debut)
    _, dt_fin           = bounds_haiti(date_fin)

    # Ventes non annulées sur la période
    q_lignes = (
        db.query(BarLigneVente)
        .join(BarVente)
        .filter(
            BarVente.statut != "ANNULEE",
            BarVente.date_heure >= dt_debut,
            BarVente.date_heure <= dt_fin,
        )
    )
    lignes = filtrer_lieu(q_lignes, BarVente.lieu, lieu).all()

    cmup_map: dict[int, Decimal] = cmup_batch(db)

    ca_total    = Decimal("0")
    cogs_total  = Decimal("0")
    par_produit: dict = {}

    for l in lignes:
        ca = _dec(l.sous_total)

        if l.produit_id:
            cout_unit  = cmup_map.get(l.produit_id, Decimal("0"))
            cogs_ligne = (_dec(l.quantite) * cout_unit).quantize(Decimal("0.01"))
            key        = l.produit_id
            nom        = l.produit.nom if l.produit else str(l.produit_id)
            cat        = l.produit.categorie if l.produit else ""
        else:
            # Plat cuisine vendu via bar — utilise cout_estime si disponible
            cout_estime = (
                _dec(l.cuisine_plat.cout_estime)
                if l.cuisine_plat and l.cuisine_plat.cout_estime
                else Decimal("0")
            )
            cogs_ligne = (_dec(l.quantite) * cout_estime).quantize(Decimal("0.01"))
            key        = -(l.cuisine_plat_id or 0)
            nom        = l.cuisine_plat.nom if l.cuisine_plat else "Plat inconnu"
            cat        = "cuisine"

        ca_total   += ca
        cogs_total += cogs_ligne

        if key not in par_produit:
            par_produit[key] = {
                "produit_id":  l.produit_id,
                "produit_nom": nom,
                "categorie":   cat,
                "quantite":    Decimal("0"),
                "ca":          Decimal("0"),
                "cogs":        Decimal("0"),
                "benefice":    Decimal("0"),
                "marge_pct":   Decimal("0"),
            }
        par_produit[key]["quantite"] += _dec(l.quantite)
        par_produit[key]["ca"]       += ca
        par_produit[key]["cogs"]     += cogs_ligne

    # Calcul des bénéfices et marges par produit
    for pp in par_produit.values():
        pp["benefice"]  = pp["ca"] - pp["cogs"]
        pp["marge_pct"] = (
            (pp["benefice"] / pp["ca"] * 100).quantize(Decimal("0.01"))
            if pp["ca"] > 0 else Decimal("0")
        )
        # Conversion en float pour JSON
        for k in ("quantite", "ca", "cogs", "benefice", "marge_pct"):
            pp[k] = float(pp[k])

    benefice_net = ca_total - cogs_total

    top_produits = sorted(par_produit.values(), key=lambda x: x["ca"], reverse=True)[:10]

    return {
        "periode":      {"debut": str(date_debut), "fin": str(date_fin)},
        "ca_total":     float(ca_total),
        "cogs_total":   float(cogs_total),
        "benefice_net": float(benefice_net),
        "marge_globale": float(
            (benefice_net / ca_total * 100).quantize(Decimal("0.01"))
            if ca_total > 0 else Decimal("0")
        ),
        "nb_ventes":     filtrer_lieu(db.query(BarVente).filter(
            BarVente.statut != "ANNULEE",
            BarVente.date_heure >= dt_debut,
            BarVente.date_heure <= dt_fin,
        ), BarVente.lieu, lieu).count(),
        "top_produits":  top_produits,
        "par_produit":   list(par_produit.values()),
    }


# ══════════════════════════════════════════════════════════════════
# FAMILLES : MANGER / BOISSON (rapports de ventes du bar)
# ══════════════════════════════════════════════════════════════════
import re as _re_fam
import unicodedata as _ud_fam

FAMILLES = {"MANGER": "Manger", "BOISSON": "Boissons"}
_CATEGORIES_MANGER = {
    "plat", "plats", "repas", "nourriture", "manger", "cuisine", "viande", "viandes",
    "dessert", "desserts", "accompagnement", "accompagnements", "snack", "snacks",
    "fritaille", "fritay", "grillade", "grillades", "entree", "entrees", "sandwich",
    "sandwichs", "pizza", "pizzas", "fruits de mer", "poisson", "poissons", "soupe", "soupes",
}
_MOTS_MANGER = _re_fam.compile(
    r"\b(cabri|kabrit|poulet|poul|griot|griyo|porc|cochon|boeuf|bef|poisson|pwason|lambi|hareng|"
    r"riz|diri|banane|bannann|frite|frites|sandwich|burger|hamburger|spaghetti|pikliz|legume|"
    r"soupe|soup|bouillon|tasso|dinde|kodenn|crevette|langouste|omelette|pate|pates|pizza|"
    r"plat|assiette|salade|accra|akra|marinade|fritay|fritaille|hot ?dog|wings|ailes|"
    r"chicken|fish|beef|pork|steak|brochette|tchaka|mayi|mais|patate|igname|yanm|pain|chips)\b")


def _norm_fam(s) -> str:
    return "".join(c for c in _ud_fam.normalize("NFKD", s or "") if not _ud_fam.combining(c)).lower().strip()


def famille_auto(nom: str | None, categorie: str | None) -> str:
    """Classement automatique : catégorie de cuisine ou nom de plat → MANGER,
    sinon BOISSON."""
    if _norm_fam(categorie) in _CATEGORIES_MANGER:
        return "MANGER"
    return "MANGER" if _MOTS_MANGER.search(_norm_fam(nom)) else "BOISSON"


def famille_produit(p) -> str:
    """Famille d'un article du bar : choix manuel s'il existe, sinon auto."""
    if getattr(p, "famille", None) in FAMILLES:
        return p.famille
    return famille_auto(p.nom, p.categorie)
