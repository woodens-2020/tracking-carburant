"""
Routes API POS bar/restaurant — préfixe /api/pos
Protégées automatiquement par AuthMiddleware (session cookie ou X-API-Key).
"""
from __future__ import annotations

import base64
import os
from datetime import date as date_type, datetime, timezone, time
from decimal import Decimal
from typing import List, Optional
from tz_utils import today_haiti, bounds_haiti, HAITI_TZ

from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile, File
from fastapi.responses import StreamingResponse, Response
from pydantic import BaseModel, Field, validator, model_validator
from sqlalchemy import func, or_, exists
from sqlalchemy.orm import Session, joinedload, selectinload

from database import get_db
from models import (
    Produit,
    BarCategorie, BarProduit, BarPrixHistorique, BarAchat, BarAchatDepense,
    BarMouvementStock, BarVente, BarLigneVente, BarCredit, BarRemboursement,
    BarCommande, BarLigneCommande, BarPaiementEmploye, BarSessionCaisse,
    Employe, Utilisateur, CuisinePlat, RenflouementDepartement, Client,
    BarDepense,
)
from pos_service import (
    stock_courant, stock_tous_produits, stock_par_lieu_tous_produits,
    prix_actif, cmup, cmup_batch, prix_actif_batch,
    encaisser_vente as _encaisser, annuler_vente as _annuler,
    encaisser_commande as _enc_commande, stats_bar,
    LIEUX_VALIDES, DEPARTEMENT_LIBELLE, normaliser_lieu, clause_lieu, filtrer_lieu, lieu_de,
    cash_vente, lieu_bar_caissiere,
)

router = APIRouter(prefix="/api/pos", tags=["POS Bar"])


def _dept(request: Request,
          lieu: Optional[str] = Query(None, description="DEVANT (Bar) ou PISCINE — vide = tous départements"),
          db: Session = Depends(get_db)) -> Optional[str]:
    """Département demandé par l'écran (Bar ou Piscine) — voir
    pos_service.DEPARTEMENT_LIBELLE. Toutes les listes, analyses et caisses
    du module le prennent en paramètre pour ne jamais mélanger les deux.

    Une caissière dont la session est ouverte dans un bar reste dans CE bar :
    le bar de sa session remplace celui de l'écran (voir lieu_bar_caissiere)."""
    try:
        lieu = normaliser_lieu(lieu)
    except ValueError as e:
        raise HTTPException(422, str(e))
    if lieu is not None:
        lieu_session = lieu_bar_caissiere(_uid(request), db)
        if lieu_session:
            return lieu_session
    return lieu


def _renfl_departement(lieu: Optional[str]) -> str:
    return "PISCINE" if lieu == "PISCINE" else "BAR"


def _user(request: Request):
    return getattr(request.state, "user", None)


def _uid(request: Request) -> int | None:
    u = _user(request)
    return u.id if u else None


_LIEU_LABEL = {"DEVANT": "Bar Devant", "PISCINE": "Bar Piscine"}


def _valider_lieu_coherent(p: BarProduit, lieu: str) -> None:
    """Empêche de mélanger le stock des deux bars : un produit dont le
    catalogue est exclusif à un bar (p.lieu renseigné, voir models.py) ne
    peut recevoir un mouvement (réception ou ajustement) que pour CE bar —
    sinon une erreur de sélection contaminerait les chiffres de l'autre bar
    avec un produit qui n'y appartient même pas. Un produit sans lieu
    (créé avant la séparation des catalogues, partagé) n'est pas restreint."""
    if p.lieu and lieu != p.lieu:
        raise HTTPException(
            422,
            f"« {p.nom} » appartient au catalogue {_LIEU_LABEL.get(p.lieu, p.lieu)} — "
            f"impossible d'enregistrer un mouvement de stock pour {_LIEU_LABEL.get(lieu, lieu)}.",
        )


def _require_pdg_ou_admin_pos(request: Request, db: Session = Depends(get_db)) -> Utilisateur:
    """Même logique que main.require_pdg_ou_admin — dupliquée ici pour
    éviter un import circulaire entre routers."""
    user = _user(request)
    if not user:
        raise HTTPException(403, "Non autorisé")
    if user.role in ("pdg", "admin"):
        return user
    if user.role_id:
        u = db.get(Utilisateur, user.id)
        if u and u.role_obj and u.role_obj.permissions.get("admin", False):
            return u
    raise HTTPException(403, "Accès réservé au PDG et aux administrateurs")


def _require_admin_pos(request: Request, db: Session = Depends(get_db)) -> Utilisateur:
    """Même logique que main.require_admin — dupliquée ici pour éviter un
    import circulaire. Réservé strictement aux administrateurs (pas le PDG)
    pour la définition du statut crédit d'un client, à la demande explicite."""
    user = _user(request)
    if not user:
        raise HTTPException(403, "Accès réservé aux administrateurs")
    if user.role == "admin":
        return user
    if user.role_id:
        u = db.get(Utilisateur, user.id)
        if u and u.role_obj and u.role_obj.permissions.get("admin", False):
            return u
    raise HTTPException(403, "Accès réservé aux administrateurs")


# ══════════════════════════════════════════════════════════════════
# CLIENTS RÉGULIERS — répertoire partagé (recherche + ajout)
# ══════════════════════════════════════════════════════════════════

class ClientIn(BaseModel):
    nom:       str
    telephone: Optional[str] = None
    notes:     Optional[str] = None


def _client_dict(c: Client) -> dict:
    return {
        "id": c.id, "nom": c.nom, "telephone": c.telephone,
        "statut_credit": c.statut_credit,
    }


@router.get("/clients")
def rechercher_clients(
    q: Optional[str] = Query(default=None),
    limit: int = Query(20, le=100),
    db: Session = Depends(get_db),
):
    query = db.query(Client)
    if q and q.strip():
        query = query.filter(Client.nom.ilike(f"%{q.strip()}%"))
    rows = query.order_by(Client.nom).limit(limit).all()
    return [_client_dict(c) for c in rows]


@router.post("/clients", status_code=201)
def creer_client(data: ClientIn, db: Session = Depends(get_db)):
    nom = data.nom.strip()
    if not nom:
        raise HTTPException(400, "Le nom est requis.")
    # Évite les doublons évidents (même nom, insensible à la casse) — renvoie
    # le client existant plutôt que d'en créer un second silencieusement.
    existant = db.query(Client).filter(func.lower(Client.nom) == nom.lower()).first()
    if existant:
        return {**_client_dict(existant), "existant": True}
    c = Client(
        nom=nom,
        telephone=(data.telephone or "").strip() or None,
        notes=(data.notes or "").strip() or None,
    )
    db.add(c); db.commit(); db.refresh(c)
    return {**_client_dict(c), "existant": False}


class ClientStatutIn(BaseModel):
    statut_credit: str


@router.put("/clients/{client_id}/statut")
def definir_statut_credit_client(
    client_id: int, data: ClientStatutIn, db: Session = Depends(get_db),
    _user: Utilisateur = Depends(_require_admin_pos),
):
    """Éligibilité au crédit — réservé aux administrateurs. Un client
    NON_ELIGIBLE bloque toute nouvelle vente à crédit à son nom (voir
    pos_service.encaisser_vente)."""
    if data.statut_credit not in ("ELIGIBLE", "NON_ELIGIBLE"):
        raise HTTPException(400, "statut_credit invalide — 'ELIGIBLE' ou 'NON_ELIGIBLE'.")
    c = db.query(Client).filter_by(id=client_id).first()
    if not c:
        raise HTTPException(404, "Client introuvable.")
    c.statut_credit = data.statut_credit
    db.commit(); db.refresh(c)
    return _client_dict(c)


# ══════════════════════════════════════════════════════════════════
# Schémas Pydantic
# ══════════════════════════════════════════════════════════════════

class ProduitIn(BaseModel):
    nom:                 str
    categorie:           str
    unite:               str = "unite"
    code_barre:          Optional[str] = None
    actif:               bool = True
    seuil_alerte_stock:  float = 0.0
    prix_initial:        Optional[float] = None
    vendu_par_caisse:    bool = False
    unites_par_caisse:   Optional[int] = None
    # Bar Devant ou Bar Piscine — catalogue exclusif à ce bar. Optionnel :
    # NULL (comportement par défaut, création ou modification) = vendable
    # aux deux bars, stock compté séparément pour chacun. Ne choisir un bar
    # que pour un article vraiment exclusif à ce bar — pas juste parce
    # qu'il n'a pour l'instant de stock que d'un côté.
    lieu:                Optional[str] = None

    @validator('unites_par_caisse')
    def valider_caisse(cls, v, values):
        if values.get('vendu_par_caisse') and (v is None or v < 1):
            raise ValueError('unites_par_caisse est obligatoire et doit être ≥ 1 lorsque vendu_par_caisse=True')
        return v

    @validator('lieu')
    def check_lieu(cls, v):
        if v in (None, ""):
            return None
        if v.upper() not in LIEUX_VALIDES:
            raise ValueError("lieu doit être DEVANT ou PISCINE.")
        return v.upper()


class ApprovisionnementIn(BaseModel):
    nb_caisses:        int   = Field(0, ge=0)
    nb_unites_vrac:    int   = Field(0, ge=0)
    prix_achat_caisse: Optional[float] = Field(None, gt=0)
    notes:             Optional[str]   = None
    lieu:              str             # DEVANT ou PISCINE — requis, où la marchandise est reçue

    @validator('nb_unites_vrac')
    def valider_quantite(cls, v, values):
        if v == 0 and values.get('nb_caisses', 0) == 0:
            raise ValueError('Saisir au moins nb_caisses > 0 ou nb_unites_vrac > 0')
        return v

    @validator('lieu')
    def check_lieu(cls, v):
        if not v or v.upper() not in LIEUX_VALIDES:
            raise ValueError("Choisissez le bar (Bar Devant ou Bar Piscine).")
        return v.upper()


class PrixIn(BaseModel):
    prix: float = Field(gt=0)


class DepenseItem(BaseModel):
    description: str
    montant:     float = Field(gt=0)


class AchatIn(BaseModel):
    # Exactement un des deux doit être renseigné
    produit_id:          Optional[int] = None   # bar_produits (crée mouvement de stock)
    station_produit_id:  Optional[int] = None   # produits — carburants (pas de mouvement stock bar)
    quantite:            float = Field(gt=0)
    quantite_type:       str   = "unite"         # "unite" ou "caisse" (bar seulement)
    prix_achat_unitaire: float = Field(gt=0)
    fournisseur:         Optional[str] = None
    notes:               Optional[str] = None
    depenses:            List[DepenseItem] = []
    lieu:                Optional[str] = None   # département acheteur (DEVANT/PISCINE)


class BarDepenseIn(BaseModel):
    description: str
    montant:     float = Field(gt=0)
    categorie:   Optional[str] = None
    fournisseur: Optional[str] = None
    notes:       Optional[str] = None
    date_depense: Optional[date_type] = None
    lieu:        Optional[str] = None


class AjustementIn(BaseModel):
    produit_id:     int
    # AJUSTEMENT : quantité RÉELLE comptée (valeur cible, jamais négative) —
    # le serveur calcule lui-même l'écart avec le stock enregistré.
    # PERTE/CASSE/VOLONTAIRE : taille de l'événement (toujours positive).
    quantite:       float
    type_mouvement: str = "AJUSTEMENT"   # AJUSTEMENT, PERTE, CASSE, VOLONTAIRE
    motif:          Optional[str] = None   # optionnel — un motif par défaut est généré si absent
    lieu:           str     # DEVANT ou PISCINE — requis pour tout ajustement manuel

    @validator("type_mouvement")
    def check_type(cls, v):
        if v not in ("AJUSTEMENT", "PERTE", "CASSE", "VOLONTAIRE"):
            raise ValueError("type_mouvement doit être AJUSTEMENT, PERTE, CASSE ou VOLONTAIRE")
        return v

    @validator("lieu")
    def check_lieu(cls, v):
        if not v or v.upper() not in LIEUX_VALIDES:
            raise ValueError("Choisissez le bar (Bar Devant ou Bar Piscine).")
        return v.upper()


class LigneVenteIn(BaseModel):
    produit_id:      Optional[int]   = None
    cuisine_plat_id: Optional[int]   = None
    prix_unitaire:   Optional[float] = None   # requis si cuisine_plat_id
    quantite:        float = Field(gt=0)

    @model_validator(mode="after")
    def check_produit_ou_plat(self):
        if self.produit_id is None and self.cuisine_plat_id is None:
            raise ValueError("produit_id ou cuisine_plat_id est requis")
        return self


class VenteIn(BaseModel):
    lignes:          List[LigneVenteIn]
    caissier_id:     Optional[int]  = None
    mode_paiement:   str            = "CASH"
    montant_paye:    Optional[float]= None
    client_nom:      Optional[str]  = None
    client_id:       Optional[int]  = None
    client_contact:  Optional[str]  = None
    date_echeance:   Optional[date_type] = None
    # Département de l'écran de caisse (DEVANT/PISCINE) — utilisé seulement
    # si le caissier n'a pas de session (la session fait toujours foi).
    lieu:            Optional[str]  = None
    # Devise remise par le client (voir devise.py) — HTG par défaut.
    devise:          Optional[str]  = "HTG"
    taux_change:     Optional[float] = None

    @validator("mode_paiement")
    def check_mode(cls, v):
        if v.upper() not in ("CASH", "CREDIT", "MIXTE"):
            raise ValueError("mode_paiement doit être CASH, CREDIT ou MIXTE")
        return v.upper()


class LigneCommandeIn(BaseModel):
    produit_id: int
    quantite:   float = Field(gt=0)
    notes:      Optional[str] = None


class AjoutLigneIn(BaseModel):
    produit_id: int
    quantite:   float = Field(gt=0, default=1.0)


class CommandeIn(BaseModel):
    numero_table: Optional[str] = None
    client:       Optional[str] = None
    caissier_id:  Optional[int] = None
    lignes:       List[LigneCommandeIn] = []


class EncaisserCommandeIn(BaseModel):
    mode_paiement:  str            = "CASH"
    # Qui encaisse et où : la vente rejoint la session EN_COURS de ce caissier
    # (et donc son bar et son rapport de session). Sans session, `lieu` dit le
    # bar (DEVANT/PISCINE) choisi à l'encaissement.
    caissier_id:    Optional[int]  = None
    lieu:           Optional[str]  = None
    montant_paye:   Optional[float]= None
    client_nom:     Optional[str]  = None
    client_id:      Optional[int]  = None
    client_contact: Optional[str]  = None
    client_nif:     Optional[str]  = None
    date_echeance:  Optional[date_type] = None


class RemboursementIn(BaseModel):
    montant: float = Field(gt=0)          # dans la devise ci-dessous
    notes:   Optional[str] = None
    devise:  Optional[str] = "HTG"        # HTG | USD
    taux_change: Optional[float] = None


class ModifierCreditIn(BaseModel):
    client_nom:     Optional[str] = None
    client_contact: Optional[str] = None
    client_nif:     Optional[str] = None
    date_echeance:  Optional[str] = None
    statut:         Optional[str] = None


class PaiementEmployeIn(BaseModel):
    employe_id:    int
    montant:       float = Field(gt=0)
    type_paiement: str   = "SALAIRE"
    mode:          str   = "CASH"
    periode_debut: Optional[date_type] = None
    periode_fin:   Optional[date_type] = None
    notes:         Optional[str] = None
    lieu:          Optional[str] = None   # département payeur (DEVANT/PISCINE)

    @validator("type_paiement")
    def check_type_paie(cls, v):
        if v.upper() not in ("SALAIRE", "AVANCE", "BONUS", "COMMISSION"):
            raise ValueError("type_paiement invalide")
        return v.upper()


# ══════════════════════════════════════════════════════════════════
# CATÉGORIES
# ══════════════════════════════════════════════════════════════════

_COULEURS_DEFAUT = {
    'boisson': '#3fb6a8', 'alcool': '#a78bfa', 'soft': '#60a5fa',
    'plat': '#f7a93b', 'snack': '#fb923c', 'tabac': '#f87171',
    'dessert': '#f472b6', 'autre': '#94a3b8',
}

def _get_or_create_categorie(nom: str, db: Session) -> BarCategorie:
    """Retourne la catégorie existante ou en crée une nouvelle."""
    nom_clean = nom.strip().lower()
    cat = db.query(BarCategorie).filter_by(nom=nom_clean).first()
    if not cat:
        cat = BarCategorie(nom=nom_clean, couleur=_COULEURS_DEFAUT.get(nom_clean, '#94a3b8'))
        db.add(cat)
        db.flush()
    return cat


@router.get("/categories")
def liste_categories(db: Session = Depends(get_db)):
    cats = db.query(BarCategorie).order_by(BarCategorie.nom).all()
    return [
        {
            "id":       c.id,
            "nom":      c.nom,
            "couleur":  c.couleur,
            "nb_produits": db.query(BarProduit).filter_by(categorie=c.nom).count(),
        }
        for c in cats
    ]


class CategorieIn(BaseModel):
    nom: str
    couleur: Optional[str] = None


@router.post("/categories", status_code=201)
def creer_categorie(data: CategorieIn, db: Session = Depends(get_db)):
    cat = _get_or_create_categorie(data.nom, db)
    if data.couleur:
        cat.couleur = data.couleur
    db.commit()
    return {"id": cat.id, "nom": cat.nom, "couleur": cat.couleur}


@router.put("/categories/{cat_id}", status_code=200)
def renommer_categorie(cat_id: int, data: CategorieIn, db: Session = Depends(get_db)):
    """Renomme une catégorie — ON UPDATE CASCADE met à jour bar_produits.categorie."""
    cat = db.query(BarCategorie).filter_by(id=cat_id).first()
    if not cat:
        raise HTTPException(404, "Catégorie introuvable")
    nouveau_nom = data.nom.strip().lower()
    if not nouveau_nom:
        raise HTTPException(422, "Nom vide.")
    if db.query(BarCategorie).filter(BarCategorie.nom == nouveau_nom, BarCategorie.id != cat_id).first():
        raise HTTPException(409, f"La catégorie '{nouveau_nom}' existe déjà.")
    old_nom = cat.nom
    cat.nom = nouveau_nom
    if data.couleur:
        cat.couleur = data.couleur
    db.commit()
    nb = db.query(BarProduit).filter_by(categorie=nouveau_nom).count()
    return {"ok": True, "ancien_nom": old_nom, "nouveau_nom": nouveau_nom, "nb_produits_mis_a_jour": nb}


@router.delete("/categories/{cat_id}", status_code=200)
def supprimer_categorie(cat_id: int, db: Session = Depends(get_db)):
    from sqlalchemy.exc import IntegrityError
    cat = db.query(BarCategorie).filter_by(id=cat_id).first()
    if not cat:
        raise HTTPException(404, "Catégorie introuvable")
    nb = db.query(BarProduit).filter_by(categorie=cat.nom).count()
    if nb > 0:
        raise HTTPException(409, f"Impossible : {nb} produit(s) utilisent cette catégorie. Réaffectez-les d'abord.")
    try:
        db.delete(cat)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Catégorie utilisée par des produits — impossible de supprimer.")
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════
# PRODUITS & PRIX
# ══════════════════════════════════════════════════════════════════

def _produit_dict(p: BarProduit, stk: Decimal, db: Session) -> dict:
    """Sérialise un BarProduit avec tous les champs calculés."""
    prix_u  = prix_actif(p.id, db) or Decimal("0")
    stk_int = int(stk)
    upc     = p.unites_par_caisse or 0
    return {
        "id":                  p.id,
        "nom":                 p.nom,
        "categorie":           p.categorie,
        "unite":               p.unite,
        "code_barre":          p.code_barre,
        "actif":               p.actif,
        "seuil_alerte_stock":  float(p.seuil_alerte_stock),
        "stock_courant":       float(stk),
        "stock_unites":        stk_int,
        "vendu_par_caisse":    p.vendu_par_caisse,
        "unites_par_caisse":   upc if p.vendu_par_caisse else None,
        "caisses_completes":   (stk_int // upc) if (p.vendu_par_caisse and upc > 0) else None,
        "unites_restantes":    (stk_int %  upc) if (p.vendu_par_caisse and upc > 0) else None,
        "prix_actif":          float(prix_u),
        "prix_vente_unite":    float(prix_u),
        "prix_vente_caisse":   float(prix_u * upc) if (p.vendu_par_caisse and upc > 0) else None,
        "stock_bas":           float(stk) <= float(p.seuil_alerte_stock) and float(p.seuil_alerte_stock) > 0,
        "cmup":                float(cmup(p.id, db)),
        "a_photo":             bool(p.photo_base64),
        "date_creation":       p.date_creation.isoformat() if p.date_creation else None,
        "lieu":                p.lieu,
    }


@router.get("/produits")
def liste_produits(actif: Optional[bool] = None, lieu: Optional[str] = None, db: Session = Depends(get_db)):
    """Tous les produits du bar, avec stock courant, caisse/unité et prix actif.

    `lieu` filtre sur le catalogue d'un bar précis (DEVANT/PISCINE) tout en
    gardant visibles les articles pas encore réaffectés (lieu NULL,
    catalogue créé avant la séparation) — voir BarProduit.lieu.
    """
    q = db.query(BarProduit)
    if actif is not None:
        q = q.filter(BarProduit.actif == actif)
    lieu_maj = None
    if lieu:
        lieu_maj = lieu.upper()
        if lieu_maj not in LIEUX_VALIDES:
            raise HTTPException(422, "lieu doit être DEVANT ou PISCINE.")
        q = q.filter(or_(BarProduit.lieu == lieu_maj, BarProduit.lieu.is_(None)))
    produits = q.order_by(BarProduit.categorie, BarProduit.nom).all()
    # Stock scopé au lieu demandé (celui de la session caissière qui vend) —
    # sans quoi un produit partagé entre les deux bars afficherait le stock
    # total des deux (celui de l'autre bar inclus) au lieu du sien propre.
    # Sans `lieu` (vue catalogue admin, Produits Bar), le total reste le
    # pool global des deux bars, comme avant.
    stocks = stock_tous_produits(db, lieu=lieu_maj)
    return [_produit_dict(p, stocks.get(p.id, Decimal("0")), db) for p in produits]


@router.get("/produits/{produit_id}")
def detail_produit(produit_id: int, db: Session = Depends(get_db)):
    """Détail d'un produit avec stock et prix."""
    p = db.query(BarProduit).filter_by(id=produit_id).first()
    if not p:
        raise HTTPException(404, "Produit introuvable")
    return _produit_dict(p, stock_courant(produit_id, db), db)


@router.post("/produits", status_code=201)
def creer_produit(data: ProduitIn, request: Request, db: Session = Depends(get_db)):
    if not data.prix_initial or data.prix_initial <= 0:
        raise HTTPException(422, "Un prix de vente initial valide est requis pour créer un produit.")
    if data.vendu_par_caisse and (not data.unites_par_caisse or data.unites_par_caisse < 1):
        raise HTTPException(422, "unites_par_caisse est obligatoire (≥ 1) pour un produit vendu par caisse.")
    # data.lieu optionnel : NULL = vendable aux deux bars (comportement par
    # défaut — voir BarProduit.lieu) ; un bar n'est choisi que pour un
    # article vraiment exclusif à ce bar.
    # Vérification doublon (insensible à la casse)
    from sqlalchemy import func as _func
    existant = db.query(BarProduit).filter(
        _func.lower(BarProduit.nom) == data.nom.strip().lower()
    ).first()
    if existant:
        raise HTTPException(409, f"Un produit nommé « {existant.nom} » existe déjà dans le catalogue.")
    _get_or_create_categorie(data.categorie, db)
    p = BarProduit(
        nom                = data.nom.strip(),
        categorie          = data.categorie.strip().lower(),
        unite              = data.unite.strip(),
        code_barre         = data.code_barre,
        actif              = data.actif,
        seuil_alerte_stock = data.seuil_alerte_stock,
        vendu_par_caisse   = data.vendu_par_caisse,
        unites_par_caisse  = data.unites_par_caisse if data.vendu_par_caisse else None,
        lieu               = data.lieu,
    )
    db.add(p)
    db.flush()
    db.add(BarPrixHistorique(
        produit_id     = p.id,
        prix           = Decimal(str(data.prix_initial)),
        date_debut     = datetime.now(tz=timezone.utc),
        date_fin       = None,
        utilisateur_id = _uid(request),
    ))
    db.commit()
    db.refresh(p)
    return {"id": p.id, "nom": p.nom, "categorie": p.categorie}


@router.put("/produits/{produit_id}")
def modifier_produit(produit_id: int, data: ProduitIn, db: Session = Depends(get_db)):
    p = db.query(BarProduit).filter_by(id=produit_id).first()
    if not p:
        raise HTTPException(404, "Produit introuvable")
    if data.vendu_par_caisse and (not data.unites_par_caisse or data.unites_par_caisse < 1):
        raise HTTPException(422, "unites_par_caisse est obligatoire (≥ 1) pour un produit vendu par caisse.")
    _get_or_create_categorie(data.categorie, db)
    p.nom                = data.nom.strip()
    p.categorie          = data.categorie.strip().lower()
    p.unite              = data.unite.strip()
    p.code_barre         = data.code_barre
    p.actif              = data.actif
    p.seuil_alerte_stock = data.seuil_alerte_stock
    p.vendu_par_caisse   = data.vendu_par_caisse
    p.unites_par_caisse  = data.unites_par_caisse if data.vendu_par_caisse else None
    p.lieu               = data.lieu
    db.commit()
    return {"ok": True}


@router.delete("/produits/{produit_id}")
def desactiver_produit(produit_id: int, db: Session = Depends(get_db)):
    p = db.query(BarProduit).filter_by(id=produit_id).first()
    if not p:
        raise HTTPException(404, "Produit introuvable")
    p.actif = False
    db.commit()
    return {"id": produit_id, "nom": p.nom, "actif": False}


# ── Photo illustrative du produit ────────────────────────────────
# Même approche que PieceJointe : base64 en base, pas de stockage fichier
# externe (les conteneurs Railway sont éphémères).
_PHOTO_MIME_AUTORISES = {"image/jpeg", "image/jpg", "image/png", "image/webp"}
_PHOTO_TAILLE_MAX      = 2 * 1024 * 1024  # 2 Mo — image illustrative, pas un scan HD


@router.post("/produits/{produit_id}/photo", status_code=201)
async def uploader_photo_produit(
    produit_id: int,
    fichier: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    p = db.query(BarProduit).filter_by(id=produit_id).first()
    if not p:
        raise HTTPException(404, "Produit introuvable")

    mime = (fichier.content_type or "").lower()
    if mime not in _PHOTO_MIME_AUTORISES:
        raise HTTPException(400, "Format non supporté — JPG, PNG ou WEBP uniquement.")

    contenu = await fichier.read()
    if not contenu:
        raise HTTPException(400, "Fichier vide.")
    if len(contenu) > _PHOTO_TAILLE_MAX:
        raise HTTPException(413, "Image trop volumineuse (max 2 Mo).")

    p.photo_base64 = base64.b64encode(contenu).decode("ascii")
    p.photo_mime   = mime
    db.commit()
    return {"ok": True, "produit_id": produit_id}


@router.get("/produits/{produit_id}/photo")
def obtenir_photo_produit(produit_id: int, db: Session = Depends(get_db)):
    p = db.query(BarProduit).filter_by(id=produit_id).first()
    if not p or not p.photo_base64:
        raise HTTPException(404, "Aucune photo pour ce produit.")
    contenu = base64.b64decode(p.photo_base64)
    return Response(content=contenu, media_type=p.photo_mime or "image/jpeg")


@router.delete("/produits/{produit_id}/photo")
def supprimer_photo_produit(produit_id: int, db: Session = Depends(get_db)):
    p = db.query(BarProduit).filter_by(id=produit_id).first()
    if not p:
        raise HTTPException(404, "Produit introuvable")
    p.photo_base64 = None
    p.photo_mime   = None
    db.commit()
    return {"ok": True}


@router.post("/produits/{produit_id}/prix", status_code=201)
def changer_prix(produit_id: int, data: PrixIn, request: Request, db: Session = Depends(get_db)):
    """Historise l'ancien prix (date_fin = maintenant) et insère le nouveau."""
    p = db.query(BarProduit).filter_by(id=produit_id).first()
    if not p:
        raise HTTPException(404, "Produit introuvable")

    now = datetime.now(tz=timezone.utc)

    # Clore le prix actuel
    ancien = (
        db.query(BarPrixHistorique)
        .filter(BarPrixHistorique.produit_id == produit_id,
                BarPrixHistorique.date_fin.is_(None))
        .first()
    )
    if ancien:
        ancien.date_fin = now

    # Vérifier cohérence : changement de prix > 50% → note dans les anomalies (non bloquant)
    if ancien and ancien.prix > 0:
        variation = abs(float(data.prix) - float(ancien.prix)) / float(ancien.prix) * 100
    else:
        variation = 0.0

    nouveau = BarPrixHistorique(
        produit_id     = produit_id,
        prix           = data.prix,
        date_debut     = now,
        utilisateur_id = _uid(request),
    )
    db.add(nouveau)
    db.commit()
    db.refresh(nouveau)
    return {
        "id":          nouveau.id,
        "prix":        float(nouveau.prix),
        "date_debut":  nouveau.date_debut.isoformat(),
        "variation_pct": round(variation, 2),
    }


@router.get("/produits/{produit_id}/historique-prix")
def historique_prix(produit_id: int, db: Session = Depends(get_db)):
    rows = (
        db.query(BarPrixHistorique)
        .filter(BarPrixHistorique.produit_id == produit_id)
        .order_by(BarPrixHistorique.date_debut.desc())
        .all()
    )
    return [
        {
            "id":         r.id,
            "prix":       float(r.prix),
            "date_debut": r.date_debut.isoformat(),
            "date_fin":   r.date_fin.isoformat() if r.date_fin else None,
            "actif":      r.date_fin is None,
        }
        for r in rows
    ]


# ══════════════════════════════════════════════════════════════════
# APPROVISIONNEMENT (logique caisse/unité)
# ══════════════════════════════════════════════════════════════════

@router.post("/produits/{produit_id}/approvisionnement", status_code=201)
def approvisionner(produit_id: int, data: ApprovisionnementIn, request: Request, db: Session = Depends(get_db)):
    """
    Ajoute du stock pour un produit.
    - Si vendu_par_caisse : nb_caisses × unites_par_caisse + nb_unites_vrac
    - Sinon : nb_unites_vrac uniquement (nb_caisses ignoré)
    Stock toujours stocké en UNITÉS dans BarMouvementStock.
    """
    p = db.query(BarProduit).filter_by(id=produit_id).first()
    if not p:
        raise HTTPException(404, "Produit introuvable")
    _valider_lieu_coherent(p, data.lieu)

    upc = p.unites_par_caisse or 1
    if p.vendu_par_caisse:
        if p.unites_par_caisse is None or p.unites_par_caisse < 1:
            raise HTTPException(422, "CONFIG_CAISSE_INVALIDE : unites_par_caisse non défini pour ce produit.")
        total_unites = data.nb_caisses * upc + data.nb_unites_vrac
    else:
        total_unites = data.nb_unites_vrac

    if total_unites <= 0:
        raise HTTPException(422, "Le total d'unités à ajouter doit être > 0.")

    now = datetime.now(tz=timezone.utc)
    motif = (
        f"Appro {data.nb_caisses} caisse(s) × {upc} u."
        + (f" + {data.nb_unites_vrac} vrac" if data.nb_unites_vrac else "")
        if p.vendu_par_caisse
        else f"Appro {total_unites} unités"
    ) + (f" — {data.notes}" if data.notes else "")

    achat_id = None
    if data.prix_achat_caisse and data.nb_caisses > 0 and p.vendu_par_caisse:
        prix_unitaire = Decimal(str(data.prix_achat_caisse)) / Decimal(str(upc))
        achat = BarAchat(
            produit_id          = produit_id,
            quantite            = Decimal(str(total_unites)),
            prix_achat_unitaire = prix_unitaire,
            utilisateur_id      = _uid(request),
            notes               = f"Caisse G{data.prix_achat_caisse:.2f} / {upc} u.",
            lieu                = data.lieu,
        )
        db.add(achat)
        db.flush()
        achat_id = achat.id

    db.add(BarMouvementStock(
        produit_id     = produit_id,
        quantite       = Decimal(str(total_unites)),
        type_mouvement = "ENTREE",
        motif          = motif,
        achat_id       = achat_id,
        lieu           = data.lieu,
        date_mouvement = now,
        utilisateur_id = _uid(request),
    ))

    employe = _user(request)
    employe_nom = employe.nom_complet if employe else "Utilisateur inconnu"
    from tz_utils import now_haiti
    quand = now_haiti().strftime("%d/%m/%Y à %H:%M")
    detail_qte = (
        f"{data.nb_caisses} caisse(s) × {upc} u." + (f" + {data.nb_unites_vrac} vrac" if data.nb_unites_vrac else "")
        if p.vendu_par_caisse
        else f"{total_unites} unité(s)"
    )
    message = f"{employe_nom} · {quand} · {detail_qte} ({total_unites} unités au total)"
    if data.prix_achat_caisse:
        message += f" · G{data.prix_achat_caisse:.2f}/caisse"
    if data.notes:
        message += f" · {data.notes}"

    from notifications_service import creer_notification
    creer_notification(
        db, module="pos", type_="approvisionnement",
        titre=f"Approvisionnement — {p.nom}",
        message=message,
        lien="pos-stock",
        dedupe_minutes=None,
    )

    db.commit()
    stk_apres = stock_courant(produit_id, db)
    return {
        "ok":               True,
        "total_unites_ajoutes": total_unites,
        "nb_caisses":       data.nb_caisses,
        "nb_unites_vrac":   data.nb_unites_vrac,
        "stock_apres":      float(stk_apres),
        "caisses_apres":    (int(stk_apres) // upc) if p.vendu_par_caisse else None,
        "unites_restantes": (int(stk_apres) %  upc) if p.vendu_par_caisse else None,
    }


@router.get("/produits/{produit_id}/dernier-approvisionnement")
def dernier_approvisionnement(produit_id: int, db: Session = Depends(get_db)):
    """Dernière entrée de stock (réception/appro) pour ce produit — affichée dans
    le modal d'approvisionnement pour donner un rappel de contexte à l'employé."""
    p = db.query(BarProduit).filter_by(id=produit_id).first()
    if not p:
        raise HTTPException(404, "Produit introuvable")

    m = (
        db.query(BarMouvementStock)
        .filter(
            BarMouvementStock.produit_id == produit_id,
            BarMouvementStock.type_mouvement == "ENTREE",
        )
        .order_by(BarMouvementStock.date_mouvement.desc())
        .first()
    )
    if not m:
        return {"existe": False}

    employe = db.get(Utilisateur, m.utilisateur_id) if m.utilisateur_id else None
    return {
        "existe":       True,
        "date":         m.date_mouvement.isoformat(),
        "quantite":     float(m.quantite),
        "unite":        p.unite,
        "motif":        m.motif,
        "employe_nom":  employe.nom_complet if employe else None,
    }


# ══════════════════════════════════════════════════════════════════
# STOCK
# ══════════════════════════════════════════════════════════════════

@router.get("/stock")
def stock_global(db: Session = Depends(get_db)):
    """Stock courant calculé pour tous les produits actifs — total (pool
    commun, inchangé) + répartition Bar Devant / Bar Piscine."""
    produits = db.query(BarProduit).filter_by(actif=True).order_by(BarProduit.categorie, BarProduit.nom).all()
    stocks   = stock_par_lieu_tous_produits(db)
    return [
        {
            "produit_id":         p.id,
            "nom":                p.nom,
            "categorie":          p.categorie,
            "unite":              p.unite,
            "stock_courant":      float(stocks.get(p.id, {}).get("total", 0)),
            "stock_devant":       float(stocks.get(p.id, {}).get("devant", 0)),
            "stock_piscine":      float(stocks.get(p.id, {}).get("piscine", 0)),
            "seuil_alerte_stock": float(p.seuil_alerte_stock),
            "alerte":             stocks.get(p.id, {}).get("total", Decimal("0")) <= Decimal(str(p.seuil_alerte_stock)),
            "cmup":               float(cmup(p.id, db)),
        }
        for p in produits
    ]


@router.get("/stock/export/pdf")
def export_stock_pdf(
    recherche:     Optional[str] = None,
    disponibilite: Optional[str] = None,   # "disponible" | "non_disponible" | None
    lieu:          Optional[str] = Depends(_dept),
    db: Session = Depends(get_db),
):
    """Export PDF de la liste du stock bar — respecte les mêmes filtres
    (recherche, disponibilité) que ceux affichés à l'écran. Avec `lieu`,
    seul le stock de ce département (Bar ou Piscine) est imprimé."""
    import io
    from datetime import date as date_cls
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, HRFlowable
    from reportlab.lib.enums import TA_CENTER

    produits = db.query(BarProduit).filter_by(actif=True).order_by(BarProduit.categorie, BarProduit.nom).all()
    stocks   = stock_par_lieu_tous_produits(db)

    lignes = []
    for p in produits:
        if recherche and recherche.strip().lower() not in p.nom.lower():
            continue
        if lieu and p.lieu and p.lieu != lieu:
            continue
        row     = stocks.get(p.id, {})
        stock   = float(row.get("total", 0))
        devant  = float(row.get("devant", 0))
        piscine = float(row.get("piscine", 0))
        if lieu:
            stock = devant if lieu == "DEVANT" else piscine
        dispo = stock > 0
        if disponibilite == "disponible" and not dispo:
            continue
        if disponibilite == "non_disponible" and dispo:
            continue
        alerte = p.seuil_alerte_stock and stock <= float(p.seuil_alerte_stock)
        etat = "Alerte" if alerte else ("Épuisé" if stock <= 0 else "OK")
        if lieu:
            lignes.append([p.nom, p.categorie or "—", f"{stock:.3f}", p.unite or "—", etat])
        else:
            lignes.append([p.nom, p.categorie or "—", f"{devant:.3f}", f"{piscine:.3f}", f"{stock:.3f}", p.unite or "—", etat])

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4,
                             leftMargin=1.8*cm, rightMargin=1.8*cm,
                             topMargin=1.8*cm, bottomMargin=1.8*cm)
    ORANGE = colors.HexColor("#E8893A")
    DARK   = colors.HexColor("#1A1A2E")

    title_style = ParagraphStyle("title", fontSize=16, textColor=DARK, fontName="Helvetica-Bold", spaceAfter=4)
    sub_style   = ParagraphStyle("sub",   fontSize=10, textColor=colors.grey, spaceAfter=12)

    story = [Paragraph("Stock Piscine" if lieu == "PISCINE" else "Stock Bar", title_style)]
    filtre_txt = []
    if recherche: filtre_txt.append(f"Recherche : « {recherche} »")
    if disponibilite == "disponible": filtre_txt.append("Disponibles uniquement")
    if disponibilite == "non_disponible": filtre_txt.append("Non disponibles uniquement")
    filtre_txt.append(f"{len(lignes)} produit(s)")
    filtre_txt.append(f"Généré le {today_haiti().strftime('%d/%m/%Y')}")
    story.append(Paragraph("  ·  ".join(filtre_txt), sub_style))
    story.append(HRFlowable(width="100%", thickness=1.5, color=ORANGE))
    story.append(Spacer(1, 10))

    if lieu:
        data = [["Produit", "Catégorie", "Quantité", "Unité", "État"]] + lignes
        t = Table(data, colWidths=[6.6*cm, 3.6*cm, 2.6*cm, 2.2*cm, 2.4*cm])
    else:
        data = [["Produit", "Catégorie", "Bar Devant", "Bar Piscine", "Total", "Unité", "État"]] + lignes
        t = Table(data, colWidths=[5.0*cm, 2.8*cm, 2.1*cm, 2.1*cm, 2.1*cm, 1.6*cm, 1.7*cm])
    t.setStyle(TableStyle([
        ("BACKGROUND",   (0,0),(-1,0), DARK),
        ("TEXTCOLOR",    (0,0),(-1,0), colors.white),
        ("FONTNAME",     (0,0),(-1,0), "Helvetica-Bold"),
        ("FONTSIZE",     (0,0),(-1,-1), 9),
        ("ROWBACKGROUNDS",(0,1),(-1,-1), [colors.HexColor("#F5F5F5"), colors.white]),
        ("GRID",         (0,0),(-1,-1), 0.4, colors.HexColor("#CCCCCC")),
        ("ALIGN",        (2,0),(-1,-1), "CENTER"),
        ("BOTTOMPADDING",(0,0),(-1,-1), 5),
        ("TOPPADDING",   (0,0),(-1,-1), 5),
    ]))
    story.append(t)

    story.append(Spacer(1, 16))
    story.append(HRFlowable(width="100%", thickness=0.5, color=colors.grey))
    _nom_institution = os.getenv("BRANDING_NOM", "NATIVITE")
    story.append(Paragraph(
        f"Généré le {today_haiti().strftime('%Y-%m-%d')} — Konekta · {_nom_institution}",
        ParagraphStyle("footer", fontSize=7, textColor=colors.grey, alignment=TA_CENTER, spaceBefore=4),
    ))

    doc.build(story)
    buf.seek(0)
    fname = f"stock_{'piscine' if lieu == 'PISCINE' else 'bar'}_{today_haiti().isoformat()}.pdf"
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/stock/{produit_id}")
def stock_produit(produit_id: int, db: Session = Depends(get_db)):
    """Détail du stock + historique des mouvements pour un produit — la
    traçabilité complète de toute modification de quantité (qui, quand,
    combien, pourquoi), jamais purgée."""
    p = db.query(BarProduit).filter_by(id=produit_id).first()
    if not p:
        raise HTTPException(404, "Produit introuvable")

    mouvements = (
        db.query(BarMouvementStock)
        .filter(BarMouvementStock.produit_id == produit_id)
        .order_by(BarMouvementStock.date_mouvement.desc())
        .limit(200)
        .all()
    )
    ids_utilisateurs = {m.utilisateur_id for m in mouvements if m.utilisateur_id}
    noms_par_id = {}
    if ids_utilisateurs:
        noms_par_id = {
            u.id: u.nom_complet
            for u in db.query(Utilisateur).filter(Utilisateur.id.in_(ids_utilisateurs)).all()
        }

    return {
        "produit_id":    produit_id,
        "nom":           p.nom,
        "stock_courant": float(stock_courant(produit_id, db)),
        "stock_devant":  float(stock_courant(produit_id, db, lieu="DEVANT")),
        "stock_piscine": float(stock_courant(produit_id, db, lieu="PISCINE")),
        "prix_actif":    float(prix_actif(produit_id, db) or 0),
        "cmup":          float(cmup(produit_id, db)),
        "mouvements": [
            {
                "id":            m.id,
                "type":          m.type_mouvement,
                "quantite":      float(m.quantite),
                "motif":         m.motif,
                "date":          m.date_mouvement.isoformat(),
                "vente_id":      m.reference_vente_id,
                "achat_id":      m.achat_id,
                "lieu":          m.lieu,
                "utilisateur":   noms_par_id.get(m.utilisateur_id),
            }
            for m in mouvements
        ],
    }


@router.get("/caissiers/bilan")
def bilan_caissiers(
    debut: Optional[str] = Query(None),
    fin:   Optional[str] = Query(None),
    lieu:  Optional[str] = Depends(_dept),
    db:    Session = Depends(get_db),
):
    """
    Bilan complet de l'activité de vente de chaque caissière et administrateur.
    Inclut : CA total, nb ventes, sessions, crédits en cours, breakdown par mode.
    `lieu` : uniquement l'activité du département (Bar ou Piscine).
    """
    d_debut = date_type.fromisoformat(debut) if debut else None
    d_fin   = date_type.fromisoformat(fin)   if fin   else today_haiti()

    # Tout employé actif : caissier/admin par poste ou rôle,
    # OU ayant au moins une vente enregistrée (couvre les admins qui vendent)
    has_vente = (
        filtrer_lieu(db.query(BarVente.id)
        .filter(
            BarVente.caissier_id == Employe.id,
            BarVente.statut.in_(["PAYEE", "CREDIT_EN_COURS"]),
        ), BarVente.lieu, lieu)
        .correlate(Employe)
        .exists()
    )
    employes = (
        db.query(Employe)
        .outerjoin(Utilisateur, Employe.utilisateur_id == Utilisateur.id)
        .filter(
            Employe.actif == True,
            or_(
                func.lower(Employe.poste).contains("caissier"),
                func.lower(Employe.poste).contains("caissière"),
                func.lower(Employe.poste).contains("administrateur"),
                Utilisateur.role.in_(["admin", "pdg"]),
                has_vente,
            ),
        )
        .order_by(Employe.nom, Employe.prenom)
        .all()
    )

    today = today_haiti()
    debut_7j  = date_type.fromordinal(today.toordinal() - 7)
    debut_30j = date_type.fromordinal(today.toordinal() - 30)

    resultats = []
    for emp in employes:
        # — Ventes de la période —
        def _ventes_q(d_start, d_end):
            q = (
                db.query(BarVente)
                .filter(
                    BarVente.caissier_id == emp.id,
                    BarVente.statut.in_(["PAYEE", "CREDIT_EN_COURS"]),
                )
            )
            q = filtrer_lieu(q, BarVente.lieu, lieu)
            if d_start:
                dt, _ = bounds_haiti(d_start)
                q     = q.filter(BarVente.date_heure >= dt)
            if d_end:
                _, dt = bounds_haiti(d_end)
                q     = q.filter(BarVente.date_heure <= dt)
            return q.all()

        ventes_periode = _ventes_q(d_debut, d_fin)
        ventes_7j      = _ventes_q(debut_7j, today)
        ventes_30j     = _ventes_q(debut_30j, today)
        ventes_today   = _ventes_q(today, today)

        def _ca(ventes):
            return round(sum(float(v.montant_total or 0) for v in ventes), 2)

        ca_periode = _ca(ventes_periode)
        nb_periode = len(ventes_periode)

        # Breakdown par mode de paiement (période sélectionnée)
        modes: dict[str, float] = {}
        for v in ventes_periode:
            m = v.mode_paiement or "AUTRE"
            modes[m] = round(modes.get(m, 0) + float(v.montant_total or 0), 2)

        # Dernière vente
        dates_ventes = [v.date_heure for v in ventes_periode if v.date_heure]
        derniere_vente = max(dates_ventes).isoformat() if dates_ventes else None

        # — Sessions —
        sq = db.query(BarSessionCaisse).filter(BarSessionCaisse.caissier_id == emp.id)
        sq = filtrer_lieu(sq, BarSessionCaisse.lieu, lieu)
        if d_debut:
            sq = sq.filter(BarSessionCaisse.date_session >= d_debut)
        sq = sq.filter(BarSessionCaisse.date_session <= d_fin)
        sessions = sq.all()
        nb_sessions    = len(sessions)
        nb_s_encours   = sum(1 for s in sessions if s.statut == "EN_COURS")
        nb_s_soumis    = sum(1 for s in sessions if s.statut == "SOUMIS")
        nb_s_valide    = sum(1 for s in sessions if s.statut == "VALIDE")

        # — Crédits en cours (via bar_ventes -> bar_credits) —
        credits_res = (
            filtrer_lieu(db.query(func.count(BarCredit.id), func.sum(BarCredit.solde))
            .join(BarVente, BarCredit.vente_id == BarVente.id)
            .filter(
                BarVente.caissier_id == emp.id,
                BarCredit.statut.in_(["OUVERT", "EN_RETARD"]),
            ), BarVente.lieu, lieu)
            .first()
        )
        nb_credits    = credits_res[0] or 0
        solde_credits = round(float(credits_res[1] or 0), 2)

        # Ventilation journalière pour sparklines — regroupe les ventes de la
        # période (déjà récupérées ci-dessus) par jour calendaire Haïti,
        # plutôt qu'un func.date() SQL qui tronquerait dans le fuseau de la
        # session Postgres (UTC).
        par_jour_map: dict = {}
        for v in ventes_periode:
            jour = v.date_heure.astimezone(HAITI_TZ).date().isoformat()
            if jour not in par_jour_map:
                par_jour_map[jour] = {"date": jour, "ca": 0.0, "nb": 0}
            par_jour_map[jour]["ca"] += float(v.montant_total)
            par_jour_map[jour]["nb"] += 1
        par_jour = [par_jour_map[k] for k in sorted(par_jour_map)]

        resultats.append({
            "employe_id":       emp.id,
            "nom":              f"{emp.nom} {emp.prenom}",
            "poste":            emp.poste,
            "telephone":        emp.telephone,
            # Période sélectionnée
            "ca_total":         ca_periode,
            "nb_ventes":        nb_periode,
            "montant_moyen":    round(ca_periode / nb_periode, 2) if nb_periode else 0,
            "derniere_vente":   derniere_vente,
            "par_mode":         modes,
            "par_jour":         par_jour,
            # Sous-périodes fixes
            "ca_aujourd_hui":   _ca(ventes_today),
            "nb_ventes_today":  len(ventes_today),
            "ca_7j":            _ca(ventes_7j),
            "nb_ventes_7j":     len(ventes_7j),
            "ca_30j":           _ca(ventes_30j),
            "nb_ventes_30j":    len(ventes_30j),
            # Sessions
            "nb_sessions":      nb_sessions,
            "nb_s_encours":     nb_s_encours,
            "nb_s_soumis":      nb_s_soumis,
            "nb_s_valide":      nb_s_valide,
            # Crédits
            "nb_credits":       nb_credits,
            "solde_credits":    solde_credits,
        })

    total_ca     = round(sum(r["ca_total"]  for r in resultats), 2)
    total_ventes = sum(r["nb_ventes"] for r in resultats)

    return {
        "caissiers":     resultats,
        "total_ca":      total_ca,
        "total_ventes":  total_ventes,
        "periode":       {"debut": debut or "tout", "fin": d_fin.isoformat()},
    }


@router.get("/caissiers/{employe_id}/ventes")
def detail_ventes_caissier(
    employe_id:    int,
    debut:         Optional[str] = Query(None),
    fin:           Optional[str] = Query(None),
    mode_paiement: Optional[str] = Query(None),
    statut_filtre: Optional[str] = Query(None),
    lieu:          Optional[str] = Depends(_dept),
    db:            Session = Depends(get_db),
):
    """Retourne les ventes d'une caissière avec détail des lignes et résumé produits."""
    emp = db.query(Employe).filter_by(id=employe_id, actif=True).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employé introuvable")

    d_debut = date_type.fromisoformat(debut) if debut else None
    d_fin   = date_type.fromisoformat(fin)   if fin   else today_haiti()

    q = (
        db.query(BarVente)
        .filter(BarVente.caissier_id == emp.id)
        .options(
            joinedload(BarVente.lignes).joinedload(BarLigneVente.produit),
            joinedload(BarVente.lignes).joinedload(BarLigneVente.cuisine_plat),
        )
        .order_by(BarVente.date_heure.desc())
    )
    q = filtrer_lieu(q, BarVente.lieu, lieu)
    if statut_filtre in ("PAYEE", "CREDIT_EN_COURS", "ANNULEE"):
        q = q.filter(BarVente.statut == statut_filtre)
    else:
        q = q.filter(BarVente.statut.in_(["PAYEE", "CREDIT_EN_COURS"]))
    if mode_paiement:
        q = q.filter(BarVente.mode_paiement == mode_paiement)
    if d_debut:
        dt, _ = bounds_haiti(d_debut)
        q     = q.filter(BarVente.date_heure >= dt)
    _, dt_fin = bounds_haiti(d_fin)
    q = q.filter(BarVente.date_heure <= dt_fin)
    ventes = q.all()

    rows = []
    for v in ventes:
        lignes = []
        for l in (v.lignes or []):
            nom_prod = "—"
            if l.produit:
                nom_prod = l.produit.nom
            elif l.cuisine_plat:
                nom_prod = l.cuisine_plat.nom
            lignes.append({
                "produit": nom_prod,
                "qte":     float(l.quantite),
                "pu":      float(l.prix_unitaire_applique),
                "total":   float(l.sous_total),
            })
        credit = db.query(BarCredit).filter_by(vente_id=v.id).first()
        rows.append({
            "vente_id":      v.id,
            "numero":        v.numero_ticket,
            "date_heure":    v.date_heure.isoformat() if v.date_heure else None,
            "montant_total": float(v.montant_total or 0),
            "mode_paiement": v.mode_paiement,
            "statut":        v.statut,
            "client_nom":    v.client_nom,
            "lignes":        lignes,
            "credit_solde":  float(credit.solde or 0) if credit else None,
            "credit_statut": credit.statut if credit else None,
        })

    # Résumé par produit (top 15 par CA)
    produits_map: dict[str, dict] = {}
    for r in rows:
        for l in r["lignes"]:
            n = l["produit"]
            if n not in produits_map:
                produits_map[n] = {"nom": n, "qte": 0.0, "ca": 0.0}
            produits_map[n]["qte"] = round(produits_map[n]["qte"] + l["qte"], 3)
            produits_map[n]["ca"]  = round(produits_map[n]["ca"]  + l["total"], 2)
    top_produits = sorted(produits_map.values(), key=lambda x: x["ca"], reverse=True)[:15]

    return {
        "employe_id":   emp.id,
        "nom":          f"{emp.nom} {emp.prenom}",
        "poste":        emp.poste,
        "ventes":       rows,
        "total_ca":     round(sum(r["montant_total"] for r in rows), 2),
        "nb_ventes":    len(rows),
        "top_produits": top_produits,
    }


@router.get("/fiche-technique")
def fiche_technique_bar(lieu: Optional[str] = Depends(_dept), db: Session = Depends(get_db)):
    """
    Fiche technique du stock bar avant un nouvel achat :
    stock courant + potentiel de CA + marge + ventes depuis dernier achat.
    `lieu` : catalogue et stock du seul département (Bar ou Piscine).
    """
    q_prod = db.query(BarProduit).filter_by(actif=True)
    if lieu:
        q_prod = q_prod.filter(or_(BarProduit.lieu == lieu, BarProduit.lieu.is_(None)))
    produits = q_prod.order_by(BarProduit.categorie, BarProduit.nom).all()
    stocks    = stock_tous_produits(db, lieu=lieu)
    prix_map  = prix_actif_batch(db)
    cmup_map  = cmup_batch(db)

    # Dernier APPROVISIONNEMENT (mouvement de stock ENTREE) par produit — même source
    # que le rappel affiché dans le modal "Approvisionner" (Produits Bar), utilisée ici
    # pour l'écoulement et la quantité disponible. Contrairement à BarAchat, ça capture
    # aussi les appros rapides enregistrés sans prix (pas de ligne BarAchat créée dans
    # ce cas) — et un mouvement de stock n'existe jamais tant qu'un achat n'est pas
    # confirmé, donc pas besoin de filtrer par statut ici.
    derniers_appros: dict[int, BarMouvementStock] = {}
    _q_appro = (
        db.query(BarMouvementStock.produit_id, func.max(BarMouvementStock.date_mouvement))
        .filter(BarMouvementStock.type_mouvement == "ENTREE")
    )
    if lieu:
        _q_appro = _q_appro.filter(BarMouvementStock.lieu == lieu)
    for pid, max_date in _q_appro.group_by(BarMouvementStock.produit_id).all():
        _q_mvt = (
            db.query(BarMouvementStock)
            .filter(
                BarMouvementStock.produit_id == pid,
                BarMouvementStock.date_mouvement == max_date,
                BarMouvementStock.type_mouvement == "ENTREE",
            )
        )
        if lieu:
            _q_mvt = _q_mvt.filter(BarMouvementStock.lieu == lieu)
        mvt = _q_mvt.first()
        if mvt:
            derniers_appros[pid] = mvt

    # Dernier achat TOUS STATUTS par produit — sert à l'affichage de la date/qté commande
    derniers_achats_tous: dict[int, BarAchat] = {}
    for pid, max_date in (
        filtrer_lieu(db.query(BarAchat.produit_id, func.max(BarAchat.date_achat))
        .filter(BarAchat.produit_id.isnot(None)), BarAchat.lieu, lieu)
        .group_by(BarAchat.produit_id)
        .all()
    ):
        achat = (
            filtrer_lieu(db.query(BarAchat)
            .filter(BarAchat.produit_id == pid, BarAchat.date_achat == max_date), BarAchat.lieu, lieu)
            .first()
        )
        if achat:
            derniers_achats_tous[pid] = achat

    # Quantité écoulée (SORTIE_VENTE) depuis le dernier approvisionnement
    sorties_depuis_appro: dict[int, float] = {}
    for p in produits:
        appro_ref = derniers_appros.get(p.id)
        if appro_ref:
            _q_sortie = db.query(func.sum(BarMouvementStock.quantite)).filter(
                BarMouvementStock.produit_id == p.id,
                BarMouvementStock.type_mouvement == "SORTIE_VENTE",
                BarMouvementStock.date_mouvement >= appro_ref.date_mouvement,
            )
            if lieu:
                _q_sortie = _q_sortie.filter(BarMouvementStock.lieu == lieu)
            qte = _q_sortie.scalar()
            sorties_depuis_appro[p.id] = abs(float(qte or 0))

    resultats = []
    for p in produits:
        stock     = float(stocks.get(p.id, 0))
        prix      = float(prix_map.get(p.id) or 0)
        cout_moy  = float(cmup_map.get(p.id, 0))
        stock_pos = max(stock, 0)

        potentiel_ca   = round(stock_pos * prix, 2)
        valeur_stock   = round(stock_pos * cout_moy, 2)

        # Pour affichage : prendre le dernier achat tous statuts (même EN_ATTENTE)
        last = derniers_achats_tous.get(p.id)

        # Quantité disponible : désormais le stock courant lui-même, qui est
        # redevenu une source fiable maintenant que la confirmation d'un achat ne
        # touche plus le stock (seul un approvisionnement explicite le fait) — plus
        # besoin de reconstruire un chiffre à partir du dernier mouvement. Jamais
        # négatif à l'affichage : une anomalie de stock négatif est déjà détectée
        # et remontée ailleurs dans le système, pas ici.
        appro          = derniers_appros.get(p.id)
        ecoulement_val = round(sorties_depuis_appro.get(p.id, 0), 3)
        qte_disponible = round(max(stock, 0), 3)

        resultats.append({
            "produit_id":                  p.id,
            "nom":                         p.nom,
            "categorie":                   p.categorie,
            "unite":                       p.unite,
            "stock_courant":               round(stock, 3),
            "prix_vente":                  round(prix, 2),
            "cmup":                        round(cout_moy, 4),
            "valeur_stock":                valeur_stock,
            "potentiel_ca":                potentiel_ca,
            "ecoulement":                  ecoulement_val,
            "derniere_qte_commandee":      float(last.quantite) if last else None,
            "dernier_prix_achat":          float(last.prix_achat_unitaire) if last else None,
            "dernier_achat":               last.date_achat.isoformat() if last else None,
            "dernier_achat_statut":        last.statut if last else None,
            "dernier_approvisionnement":   appro.date_mouvement.isoformat() if appro else None,
            "derniere_qte_approvisionnee": float(appro.quantite) if appro else None,
            "quantite_disponible":         qte_disponible,
            "seuil_alerte":               float(p.seuil_alerte_stock),
            "en_alerte":                  stock <= float(p.seuil_alerte_stock),
            "rupture":                    stock <= 0,
        })

    total_potentiel_ca = sum(r["potentiel_ca"]  for r in resultats)
    total_valeur_stock = sum(r["valeur_stock"]  for r in resultats)
    return {
        "produits":            resultats,
        "total_potentiel_ca":  round(total_potentiel_ca, 2),
        "total_valeur_stock":  round(total_valeur_stock, 2),
        "total_marge_nette":   round(total_potentiel_ca - total_valeur_stock, 2),
    }


@router.get("/achats/produits-tous")
def tous_les_produits_achetables(lieu: Optional[str] = Depends(_dept), db: Session = Depends(get_db)):
    """Retourne tous les produits disponibles pour un achat (bar + station).
    `lieu` : seulement le catalogue du département (Bar ou Piscine)."""
    q_bar = db.query(BarProduit).filter_by(actif=True)
    if lieu:
        q_bar = q_bar.filter(or_(BarProduit.lieu == lieu, BarProduit.lieu.is_(None)))
    bar   = q_bar.order_by(BarProduit.categorie, BarProduit.nom).all()
    stati = db.query(Produit).filter_by(actif=True).order_by(Produit.nom).all()
    return {
        "bar": [
            {
                "id":               p.id,
                "nom":              p.nom,
                "categorie":        p.categorie,
                "unite":            p.unite,
                "vendu_par_caisse": p.vendu_par_caisse,
                "unites_par_caisse":p.unites_par_caisse,
                "prix_vente_unite": float(prix_actif(p.id, db) or 0),
                "type":             "bar",
            }
            for p in bar
        ],
        "station": [
            {
                "id":               p.id,
                "nom":              p.nom,
                "categorie":        "carburant",
                "unite":            "gallon",
                "vendu_par_caisse": False,
                "unites_par_caisse":None,
                "type":             "station",
            }
            for p in stati
        ],
    }


def _achat_dict(a: BarAchat) -> dict:
    """Sérialise un BarAchat en résolvant le produit (bar ou station)."""
    if a.produit_id and a.bar_produit:
        p = a.bar_produit
        nom      = p.nom
        cat      = p.categorie
        unite    = p.unite
        par_caise= p.vendu_par_caisse
        upc      = p.unites_par_caisse
        ptype    = "bar"
    elif a.station_produit_id and a.station_produit:
        p = a.station_produit
        nom      = p.nom
        cat      = "carburant"
        unite    = "gallon"
        par_caise= False
        upc      = None
        ptype    = "station"
    else:
        nom = "Produit inconnu"; cat = None; unite = None; par_caise = False; upc = None; ptype = "?"

    total_dep  = sum(float(d.montant) for d in a.depenses)
    prix_total = float(a.quantite) * float(a.prix_achat_unitaire)
    return {
        "id":                  a.id,
        "produit_id":          a.produit_id,
        "station_produit_id":  a.station_produit_id,
        "produit_type":        ptype,
        "produit_nom":         nom,
        "produit_categorie":   cat,
        "produit_unite":       unite,
        "produit_par_caisse":  par_caise,
        "produit_upc":         upc,
        "quantite":            float(a.quantite),
        "prix_achat_unitaire": float(a.prix_achat_unitaire),
        "prix_marchandise":    prix_total,
        "total_depenses":      total_dep,
        "cout_total":          prix_total + total_dep,
        "fournisseur":         a.fournisseur,
        "notes":               a.notes,
        "statut":              a.statut,
        "lieu":                lieu_de(a.lieu) if a.produit_id else None,
        "date_achat":          a.date_achat.isoformat(),
        "jours":               (today_haiti() - a.date_achat.date()).days,
        "depenses": [
            {"id": d.id, "description": d.description, "montant": float(d.montant)}
            for d in a.depenses
        ],
    }


@router.get("/achats")
def liste_achats(
    produit_id:         Optional[int] = None,
    station_produit_id: Optional[int] = None,
    limit: int = Query(100, le=500),
    lieu: Optional[str] = Depends(_dept),
    db: Session = Depends(get_db),
):
    """Liste des achats (bar + station) avec dépenses et coût total.
    `lieu` : uniquement les achats bar du département (Bar ou Piscine) —
    les achats carburant n'appartiennent à aucun des deux."""
    q = db.query(BarAchat)
    if lieu:
        q = q.filter(BarAchat.produit_id.isnot(None))
        q = filtrer_lieu(q, BarAchat.lieu, lieu)
    if produit_id:
        q = q.filter(BarAchat.produit_id == produit_id)
    if station_produit_id:
        q = q.filter(BarAchat.station_produit_id == station_produit_id)
    achats = q.order_by(BarAchat.date_achat.desc()).limit(limit).all()
    from pieces_jointes_routes import compter_pieces_jointes_par_entite
    nb_pj = compter_pieces_jointes_par_entite(db, "bar_achat", [a.id for a in achats])
    resultats = []
    for a in achats:
        item = _achat_dict(a)
        item["sans_justificatif"] = nb_pj.get(a.id, 0) == 0
        resultats.append(item)
    return resultats


@router.get("/achats/en-attente")
def achats_en_attente(lieu: Optional[str] = Depends(_dept), db: Session = Depends(get_db)):
    """Achats bar en attente de confirmation stock (statut=EN_ATTENTE)."""
    achats = (
        filtrer_lieu(db.query(BarAchat)
        .filter(BarAchat.statut == "EN_ATTENTE", BarAchat.produit_id.isnot(None)), BarAchat.lieu, lieu)
        .order_by(BarAchat.date_achat.asc())
        .all()
    )
    return [_achat_dict(a) for a in achats]


@router.get("/achats/{achat_id}")
def detail_achat(achat_id: int, db: Session = Depends(get_db)):
    a = db.query(BarAchat).filter_by(id=achat_id).first()
    if not a:
        raise HTTPException(404, "Achat introuvable")
    result = _achat_dict(a)
    if a.produit_id:
        result["stock_apres"] = float(stock_courant(a.produit_id, db))
    return result


@router.post("/achats", status_code=201)
def recevoir_marchandises(data: AchatIn, request: Request,
                          lieu_ecran: Optional[str] = Depends(_dept),
                          db: Session = Depends(get_db)):
    """Enregistre un achat. Stock PAS encore mis à jour pour les produits bar (statut=EN_ATTENTE).
    Les carburants (station) sont directement CONFIRME (pas de stock bar à gérer).
    Appeler POST /achats/{id}/confirmer pour valider le stock.
    Un achat bar appartient au département qui l'enregistre (Bar ou Piscine)."""
    if bool(data.produit_id) == bool(data.station_produit_id):
        raise HTTPException(422, "Fournir soit produit_id (bar) soit station_produit_id (station), pas les deux.")
    try:
        lieu_achat = normaliser_lieu(data.lieu) or lieu_ecran
    except ValueError as e:
        raise HTTPException(422, str(e))

    qte_unites    = Decimal(str(data.quantite))
    prix_unitaire = Decimal(str(data.prix_achat_unitaire))

    if data.produit_id:
        p = db.query(BarProduit).filter_by(id=data.produit_id).first()
        if not p:
            raise HTTPException(404, "Produit bar introuvable")
        if lieu_achat:
            _valider_lieu_coherent(p, lieu_achat)
        elif p.lieu:
            lieu_achat = p.lieu
        upc = p.unites_par_caisse or 1
        if data.quantite_type == "caisse" and p.vendu_par_caisse and upc > 0:
            # Le prix saisi est un prix PAR CAISSE — le convertir en prix par
            # unité avant stockage, comme le fait déjà l'approvisionnement
            # rapide. Sans ça, quantite (convertie en unités) × prix (resté
            # au niveau caisse) surestime le coût d'un facteur upc.
            qte_unites    = Decimal(str(data.quantite)) * Decimal(str(upc))
            prix_unitaire = prix_unitaire / Decimal(str(upc))
        nom_prod = p.nom
        statut   = "EN_ATTENTE"
    else:
        s = db.query(Produit).filter_by(id=data.station_produit_id).first()
        if not s:
            raise HTTPException(404, "Produit station introuvable")
        nom_prod = s.nom
        statut   = "CONFIRME"  # carburants : pas de stock bar

    achat = BarAchat(
        produit_id          = data.produit_id,
        station_produit_id  = data.station_produit_id,
        quantite            = qte_unites,
        prix_achat_unitaire = prix_unitaire,
        fournisseur         = data.fournisseur,
        utilisateur_id      = _uid(request),
        notes               = data.notes,
        statut              = statut,
        lieu                = lieu_achat if data.produit_id else None,
    )
    db.add(achat)
    db.flush()

    for dep in data.depenses:
        db.add(BarAchatDepense(
            achat_id    = achat.id,
            description = dep.description.strip(),
            montant     = Decimal(str(dep.montant)),
        ))

    from pieces_jointes_routes import notifier_si_sans_justificatif
    notifier_si_sans_justificatif(db, "pos", f"Réception {nom_prod}", "pos-achats")

    db.commit()
    total_dep  = sum(float(d.montant) for d in data.depenses)
    prix_total = float(qte_unites) * float(prix_unitaire)
    return {
        "achat_id":         achat.id,
        "statut":           statut,
        "produit_type":     "bar" if data.produit_id else "station",
        "produit_nom":      nom_prod,
        "quantite_unites":  float(qte_unites),
        "prix_marchandise": prix_total,
        "total_depenses":   total_dep,
        "cout_total":       prix_total + total_dep,
    }


class AchatEditIn(BaseModel):
    quantite:            float = Field(gt=0)
    quantite_type:       str   = "unite"   # "unite" ou "caisse" (bar seulement)
    prix_achat_unitaire: float = Field(gt=0)
    fournisseur:         Optional[str] = None
    notes:               Optional[str] = None


@router.put("/achats/{achat_id}")
def modifier_achat(
    achat_id: int, data: AchatEditIn, db: Session = Depends(get_db),
    _user: Utilisateur = Depends(_require_pdg_ou_admin_pos),
):
    """Corrige un achat déjà enregistré (ex : prix saisi par caisse au lieu
    de par unité). Réservé au PDG/admin — un achat CONFIRME entre déjà dans
    le coût moyen pondéré du produit, donc une correction ici le recalcule
    rétroactivement."""
    a = db.query(BarAchat).filter_by(id=achat_id).first()
    if not a:
        raise HTTPException(404, "Achat introuvable")

    qte_unites    = Decimal(str(data.quantite))
    prix_unitaire = Decimal(str(data.prix_achat_unitaire))

    if a.produit_id:
        p   = db.query(BarProduit).filter_by(id=a.produit_id).first()
        upc = (p.unites_par_caisse or 1) if p else 1
        if data.quantite_type == "caisse" and p and p.vendu_par_caisse and upc > 0:
            qte_unites    = Decimal(str(data.quantite)) * Decimal(str(upc))
            prix_unitaire = prix_unitaire / Decimal(str(upc))

    a.quantite            = qte_unites
    a.prix_achat_unitaire = prix_unitaire
    a.fournisseur         = data.fournisseur
    a.notes               = data.notes
    db.commit()
    db.refresh(a)
    return _achat_dict(a)


@router.post("/achats/{achat_id}/confirmer", status_code=200)
def confirmer_achat(achat_id: int, request: Request, db: Session = Depends(get_db)):
    """Confirme un achat bar pour la comptabilité (coût moyen pondéré) — ne touche
    JAMAIS le stock. Le stock n'est mis à jour que par un approvisionnement
    explicite (modal « Approvisionner » ou réception physique comptée), jamais
    automatiquement par l'enregistrement ou la confirmation d'un achat."""
    a = db.query(BarAchat).filter_by(id=achat_id).first()
    if not a:
        raise HTTPException(404, "Achat introuvable")
    if a.statut == "CONFIRME":
        raise HTTPException(409, "Cet achat est déjà confirmé.")
    if not a.produit_id:
        raise HTTPException(422, "Seuls les achats de produits bar peuvent être confirmés.")

    p       = db.query(BarProduit).filter_by(id=a.produit_id).first()
    unite   = p.unite if p else "unité"

    a.statut = "CONFIRME"

    employe = _user(request)
    employe_nom = employe.nom_complet if employe else "Utilisateur inconnu"
    from tz_utils import now_haiti
    quand = now_haiti().strftime("%d/%m/%Y à %H:%M")
    message = (
        f"{employe_nom} · {quand} · {float(a.quantite)} {unite}(s) confirmé(s) pour la comptabilité"
        f" — pensez à faire l'approvisionnement séparément pour ajouter au stock."
    )
    if a.fournisseur:
        message += f" · Fournisseur : {a.fournisseur}"
    message += f" · G{float(a.prix_achat_unitaire):.2f}/{unite}"

    from notifications_service import creer_notification
    creer_notification(
        db, module="pos", type_="achat_confirme",
        titre=f"Achat confirmé — {p.nom if p else 'Produit'}",
        message=message,
        lien="pos-achats",
        dedupe_minutes=None,
    )

    db.commit()

    return {
        "ok":           True,
        "achat_id":     a.id,
        "produit_nom":  p.nom if p else str(a.produit_id),
        "stock_inchange": True,
    }


_MOTIF_DEFAUT_SORTIE = {
    "PERTE": "Perte",
    "CASSE": "Casse",
    "VOLONTAIRE": "Sortie volontaire (dégustation, offert, usage interne)",
}


@router.post("/stock/ajustement", status_code=201)
def ajuster_stock(data: AjustementIn, request: Request, db: Session = Depends(get_db)):
    """Ajustement manuel de stock.

    AJUSTEMENT : `quantite` est la QUANTITÉ RÉELLE comptée physiquement pour
    ce lieu — pas un écart. Le serveur calcule lui-même la différence avec
    le stock actuellement enregistré et l'applique (dans un sens comme dans
    l'autre). Compter 3 alors que le système en affichait 2 crée un mouvement
    de +1 ; compter 3 alors qu'il en affichait 5 crée un mouvement de -2.
    Recompter la même quantité déjà en place ne crée aucun mouvement (rien à
    corriger). (Avant ce correctif, `quantite` était un écart signé saisi à
    la main — peu intuitif pour un inventaire physique : l'utilisateur pense
    en « il y en a 3 », pas en « il faut ajouter 1 ».)

    PERTE/CASSE/VOLONTAIRE : `quantite` reste la taille de l'événement
    (combien perdu/cassé/prélevé), toujours une SORTIE quel que soit le
    signe saisi.

    `motif` est optionnel : un motif par défaut est généré (ex. « Ajustement
    d'inventaire : 2.000 → 3.000 bouteille ») pour que l'historique reste
    lisible même sans saisie manuelle — l'important est de garder une trace
    de CHAQUE modification, jamais de bloquer la saisie sur ce champ."""
    p = db.query(BarProduit).filter_by(id=data.produit_id).first()
    if not p:
        raise HTTPException(404, "Produit introuvable")
    _valider_lieu_coherent(p, data.lieu)
    motif = (data.motif or "").strip()

    if data.type_mouvement == "AJUSTEMENT":
        quantite_cible = Decimal(str(data.quantite))
        if quantite_cible < 0:
            raise HTTPException(422, "La quantité comptée ne peut pas être négative.")
        stock_avant = stock_courant(data.produit_id, db, lieu=data.lieu)
        qte = quantite_cible - stock_avant
        if qte == 0:
            return {
                "mouvement_id": None,
                "stock_avant": float(stock_avant),
                "stock_apres": float(stock_avant),
                "message": f"Stock déjà à {quantite_cible:.3f} {p.unite} — aucun ajustement nécessaire.",
            }
        if not motif:
            motif = f"Ajustement d'inventaire : {stock_avant:.3f} → {quantite_cible:.3f} {p.unite}"
    else:
        qte_saisie = Decimal(str(data.quantite))
        if qte_saisie == 0:
            raise HTTPException(422, "La quantité ne peut pas être nulle.")
        qte = -abs(qte_saisie)
        if not motif:
            motif = _MOTIF_DEFAUT_SORTIE[data.type_mouvement]

    mouv = BarMouvementStock(
        produit_id     = data.produit_id,
        type_mouvement = data.type_mouvement,
        quantite       = qte,
        motif          = motif,
        lieu           = data.lieu,
        utilisateur_id = _uid(request),
    )
    db.add(mouv)
    db.commit()

    return {
        "mouvement_id": mouv.id,
        "stock_apres":  float(stock_courant(data.produit_id, db)),
        "stock_apres_lieu": float(stock_courant(data.produit_id, db, lieu=data.lieu)),
    }


@router.post("/stock/{produit_id}/reinitialiser", status_code=201)
def reinitialiser_stock(produit_id: int, lieu: str, request: Request, db: Session = Depends(get_db)):
    """Ramène le stock calculé d'un produit, POUR UN LIEU DONNÉ, à exactement
    0, via un mouvement d'ajustement compensatoire — pour repartir sur un
    nouvel inventaire authentique sans le mélanger à l'historique de
    mouvements existant. Le stock avant/après est calculé côté serveur au
    moment de l'exécution (jamais côté client) pour éviter tout écart lié à
    une vente concurrente."""
    p = db.query(BarProduit).filter_by(id=produit_id).first()
    if not p:
        raise HTTPException(404, "Produit introuvable")

    lieu = (lieu or "").upper()
    if lieu not in LIEUX_VALIDES:
        raise HTTPException(422, "Choisissez le bar (Bar Devant ou Bar Piscine).")

    stock_avant = stock_courant(produit_id, db, lieu=lieu)
    if stock_avant == 0:
        raise HTTPException(400, "Le stock de ce produit est déjà à zéro pour ce lieu.")

    mouv = BarMouvementStock(
        produit_id     = produit_id,
        type_mouvement = "AJUSTEMENT",
        quantite       = -stock_avant,
        motif          = f"Réinitialisation du stock {lieu} (nouvel inventaire) — ancien stock : {float(stock_avant):.3f} {p.unite}",
        lieu           = lieu,
        utilisateur_id = _uid(request),
    )
    db.add(mouv)
    db.commit()

    return {
        "ok":          True,
        "produit_nom": p.nom,
        "lieu":        lieu,
        "stock_avant": float(stock_avant),
        "stock_apres": 0.0,
    }


# ══════════════════════════════════════════════════════════════════
# VENTES & CAISSE
# ══════════════════════════════════════════════════════════════════

@router.post("/ventes", status_code=201)
def creer_vente(data: VenteIn, request: Request,
                lieu_ecran: Optional[str] = Depends(_dept),
                db: Session = Depends(get_db)):
    """Encaisse une vente. Transaction atomique avec rollback sur erreur."""
    payload = data.dict()
    if not payload.get("lieu"):
        payload["lieu"] = lieu_ecran
    try:
        vente = _encaisser(payload, db, utilisateur_id=_uid(request))
    except ValueError as e:
        raise HTTPException(422, str(e))
    return {
        "vente_id":        vente.id,
        "numero_ticket":   vente.numero_ticket,
        "montant_total":   float(vente.montant_total),
        # Manquaient ici (présents sur BarVente/dans GET /ventes, jamais
        # renvoyés à la création) — sans eux le reçu ne peut pas afficher le
        # montant réellement payé ni le solde dû sur une vente MIXTE/CRÉDIT,
        # même si le calcul backend est correct (voir pos_service.encaisser_vente).
        "montant_paye":    float(vente.montant_paye),
        "montant_restant": float(vente.montant_restant),
        "mode_paiement":   vente.mode_paiement,
        "statut":          vente.statut,
        "lieu":            lieu_de(vente.lieu),
        "devise":          vente.devise or "HTG",
        "montant_devise":  float(vente.montant_devise) if vente.montant_devise is not None else None,
        "taux_change":     float(vente.taux_change) if vente.taux_change is not None else None,
        "date_heure":      vente.date_heure.isoformat(),
    }


@router.get("/ventes")
def liste_ventes(
    date_debut:    Optional[date_type] = None,
    date_fin:      Optional[date_type] = None,
    caissier_id:   Optional[int]       = None,
    mode_paiement: Optional[str]       = None,
    statut:        Optional[str]       = None,
    produit_id:    Optional[int]       = None,
    heure_debut:   Optional[str]       = None,   # format "HH:MM"
    heure_fin:     Optional[str]       = None,   # format "HH:MM"
    limit:         int = Query(50, le=500),
    lieu:          Optional[str]       = Depends(_dept),
    db: Session = Depends(get_db),
):
    q = filtrer_lieu(db.query(BarVente), BarVente.lieu, lieu)
    if date_debut:
        dt, _ = bounds_haiti(date_debut)
        q     = q.filter(BarVente.date_heure >= dt)
    if date_fin:
        _, dt = bounds_haiti(date_fin)
        q     = q.filter(BarVente.date_heure <= dt)
    if caissier_id:
        q = q.filter(BarVente.caissier_id == caissier_id)
    if mode_paiement:
        q = q.filter(BarVente.mode_paiement == mode_paiement.upper())
    if statut:
        q = q.filter(BarVente.statut == statut.upper())
    if produit_id:
        sub = db.query(BarLigneVente.vente_id).filter(BarLigneVente.produit_id == produit_id)
        q   = q.filter(BarVente.id.in_(sub))

    ventes_query = (
        q.options(
            selectinload(BarVente.lignes)
            .selectinload(BarLigneVente.produit),
            selectinload(BarVente.lignes)
            .selectinload(BarLigneVente.cuisine_plat),
        )
        .order_by(BarVente.date_heure.desc())
    )

    if heure_debut or heure_fin:
        # Filtre heure appliqué en Python sur l'heure locale Haïti — une
        # comparaison SQL (extract('hour', ...)) s'exécuterait dans le fuseau
        # de la session Postgres (UTC), pas celui de l'utilisateur, et le
        # dialecte diffère entre SQLite (dev) et Postgres (prod). On récupère
        # donc sans LIMIT SQL, puis on filtre et on tronque nous-mêmes.
        def _minutes(hm: str) -> Optional[int]:
            try:
                h, m = (int(x) for x in hm.split(':'))
                return h * 60 + m
            except ValueError:
                return None
        deb_min = _minutes(heure_debut) if heure_debut else None
        fin_min = _minutes(heure_fin)   if heure_fin   else None

        def _dans_plage(v) -> bool:
            local   = v.date_heure.astimezone(HAITI_TZ)
            minutes = local.hour * 60 + local.minute
            if deb_min is not None and minutes < deb_min: return False
            if fin_min is not None and minutes > fin_min: return False
            return True

        ventes = [v for v in ventes_query.all() if _dans_plage(v)][:limit]
    else:
        ventes = ventes_query.limit(limit).all()

    def _ligne_nom(l):
        if l.produit:      return l.produit.nom
        if l.cuisine_plat: return l.cuisine_plat.nom
        return "—"

    return [
        {
            "id":              v.id,
            "numero_ticket":   v.numero_ticket,
            "date_heure":      v.date_heure.isoformat(),
            "date_vente":      v.date_heure.astimezone(HAITI_TZ).date().isoformat(),
            "montant_total":   float(v.montant_total),
            "montant_paye":    float(v.montant_paye),
            "montant_restant": float(v.montant_restant),
            "montant_credit":  float(v.montant_restant) if v.mode_paiement in ("CREDIT", "MIXTE") else 0.0,
            "mode_paiement":   v.mode_paiement,
            "statut":          v.statut,
            "client_nom":      v.client_nom,
            "lieu":            lieu_de(v.lieu),
            "devise":          v.devise or "HTG",
            "montant_devise":  float(v.montant_devise) if v.montant_devise is not None else None,
            "caissier_id":     v.caissier_id,
            "caissier_nom":    (v.caissier.nom + " " + v.caissier.prenom) if v.caissier else "Sans caissier",
            "nb_lignes":       len(v.lignes),
            "articles": [
                {
                    "nom":      _ligne_nom(l),
                    "quantite": float(l.quantite),
                    "total":    float(l.sous_total),
                }
                for l in v.lignes
            ],
        }
        for v in ventes
    ]


@router.get("/ventes/temps-reel")
def ventes_temps_reel(lieu: Optional[str] = Depends(_dept), db: Session = Depends(get_db)):
    """Ventes du jour en cours, agrégées par caissier."""
    today            = today_haiti()
    dt_debut, dt_fin = bounds_haiti(today)

    ventes = (
        filtrer_lieu(db.query(BarVente)
        .filter(
            BarVente.date_heure >= dt_debut,
            BarVente.date_heure <= dt_fin,
            BarVente.statut != "ANNULEE",
        ), BarVente.lieu, lieu)
        .all()
    )

    ca_jour   = sum(float(v.montant_total) for v in ventes)
    cash_jour = sum(cash_vente(v)[0] for v in ventes)
    cash_usd  = sum(cash_vente(v)[1] for v in ventes)

    par_caissier: dict = {}
    for v in ventes:
        cid  = v.caissier_id or 0
        nom  = v.caissier.nom + " " + v.caissier.prenom if v.caissier else "Sans caissier"
        if cid not in par_caissier:
            par_caissier[cid] = {"caissier_id": cid, "nom": nom, "nb_ventes": 0, "total": 0.0, "cash": 0.0, "cash_usd": 0.0, "credit": 0.0}
        par_caissier[cid]["nb_ventes"] += 1
        par_caissier[cid]["total"]     += float(v.montant_total)
        h, u = cash_vente(v)
        par_caissier[cid]["cash"]     += h
        par_caissier[cid]["cash_usd"] += u
        if v.mode_paiement in ("CREDIT", "MIXTE"):
            par_caissier[cid]["credit"] += float(v.montant_restant)

    ranked = sorted(par_caissier.values(), key=lambda x: x["total"], reverse=True)

    return {
        "date":         str(today),
        "nb_ventes":    len(ventes),
        "ca_jour":      ca_jour,
        "cash_jour":    cash_jour,
        "cash_usd":     round(cash_usd, 2),
        "par_caissier": ranked,
    }


@router.get("/dashboard/bar")
def dashboard_bar(
    db:            Session       = Depends(get_db),
    date_debut:    Optional[str] = None,
    date_fin:      Optional[str] = None,
    caissier_id:   Optional[int] = None,
    mode_paiement: Optional[str] = None,
    lieu:          Optional[str] = Depends(_dept),
):
    """Dashboard complet bar/restaurant — filtrable par date, employé, mode,
    et département (`lieu` : DEVANT = Bar, PISCINE = Piscine)."""
    from datetime import timedelta

    today = today_haiti()

    try:    d_debut = date_type.fromisoformat(date_debut) if date_debut else today
    except ValueError: d_debut = today
    try:    d_fin   = date_type.fromisoformat(date_fin)   if date_fin   else today
    except ValueError: d_fin = today
    if d_fin < d_debut: d_fin = d_debut

    dt_debut, _ = bounds_haiti(d_debut)
    _, dt_fin   = bounds_haiti(d_fin)

    nb_jours    = (d_fin - d_debut).days + 1
    is_single   = (d_debut == d_fin)
    d_prev_fin  = d_debut - timedelta(days=1)
    d_prev_deb  = d_prev_fin - timedelta(days=nb_jours - 1)
    dt_prev_d, _ = bounds_haiti(d_prev_deb)
    _, dt_prev_f = bounds_haiti(d_prev_fin)

    def _base_q():
        q = db.query(BarVente).filter(
            BarVente.date_heure >= dt_debut,
            BarVente.date_heure <= dt_fin,
            BarVente.statut     != "ANNULEE",
        )
        q = filtrer_lieu(q, BarVente.lieu, lieu)
        if caissier_id:   q = q.filter(BarVente.caissier_id   == caissier_id)
        if mode_paiement: q = q.filter(BarVente.mode_paiement == mode_paiement)
        return q

    ventes = _base_q().order_by(BarVente.date_heure.desc()).all()

    q_prev = filtrer_lieu(db.query(BarVente).filter(
        BarVente.date_heure >= dt_prev_d,
        BarVente.date_heure <= dt_prev_f,
        BarVente.statut     != "ANNULEE",
    ), BarVente.lieu, lieu)
    if caissier_id:   q_prev = q_prev.filter(BarVente.caissier_id   == caissier_id)
    if mode_paiement: q_prev = q_prev.filter(BarVente.mode_paiement == mode_paiement)
    ca_prev = sum(float(v.montant_total) for v in q_prev.all())

    ca      = sum(float(v.montant_total)   for v in ventes)
    cash    = sum(cash_vente(v)[0] for v in ventes)
    cash_usd = sum(cash_vente(v)[1] for v in ventes)
    credit  = sum(float(v.montant_restant) for v in ventes if v.mode_paiement in ("CREDIT", "MIXTE"))

    par_periode: dict = {}
    for v in ventes:
        if is_single:
            key = v.date_heure.astimezone(HAITI_TZ).strftime("%H")
            lbl = key + "h"
        else:
            key = v.date_heure.astimezone(HAITI_TZ).date().isoformat()
            lbl = v.date_heure.astimezone(HAITI_TZ).strftime("%d/%m")
        if key not in par_periode:
            par_periode[key] = {"label": lbl, "ca": 0.0, "nb": 0}
        par_periode[key]["ca"] += float(v.montant_total)
        par_periode[key]["nb"] += 1
    par_periode_list = [v for _, v in sorted(par_periode.items())]

    par_mode: dict = {}
    for v in ventes:
        m = v.mode_paiement or "CASH"
        par_mode[m] = par_mode.get(m, 0.0) + float(v.montant_total)

    _nom_col = func.coalesce(BarProduit.nom, CuisinePlat.nom)
    top_q = (
        db.query(
            _nom_col.label("nom"),
            func.sum(BarLigneVente.sous_total).label("total"),
            func.sum(BarLigneVente.quantite).label("quantite"),
        )
        .select_from(BarLigneVente)
        .outerjoin(BarProduit,  BarProduit.id  == BarLigneVente.produit_id)
        .outerjoin(CuisinePlat, CuisinePlat.id == BarLigneVente.cuisine_plat_id)
        .join(BarVente, BarVente.id == BarLigneVente.vente_id)
        .filter(
            BarVente.date_heure >= dt_debut,
            BarVente.date_heure <= dt_fin,
            BarVente.statut     != "ANNULEE",
        )
    )
    top_q = filtrer_lieu(top_q, BarVente.lieu, lieu)
    if caissier_id:   top_q = top_q.filter(BarVente.caissier_id   == caissier_id)
    if mode_paiement: top_q = top_q.filter(BarVente.mode_paiement == mode_paiement)
    top_prods = (
        top_q.group_by(_nom_col)
        .order_by(func.sum(BarLigneVente.sous_total).desc())
        .limit(8).all()
    )

    par_caissier: dict = {}
    for v in ventes:
        cid = v.caissier_id or 0
        nom = (v.caissier.nom + " " + v.caissier.prenom) if v.caissier else "Sans caissier"
        if cid not in par_caissier:
            par_caissier[cid] = {"nom": nom, "total": 0.0, "nb_ventes": 0, "cash": 0.0, "credit": 0.0}
        par_caissier[cid]["total"]     += float(v.montant_total)
        par_caissier[cid]["nb_ventes"] += 1
        par_caissier[cid]["cash"] += cash_vente(v)[0]
        par_caissier[cid]["cash_usd"] = par_caissier[cid].get("cash_usd", 0.0) + cash_vente(v)[1]
        if v.mode_paiement in ("CREDIT", "MIXTE"): par_caissier[cid]["credit"] += float(v.montant_restant)

    # ── Dettes & Remboursements ───────────────────────────────────────
    # Totaux globaux (toutes périodes confondues)
    def _credits_q():
        q = db.query(BarCredit)
        if lieu:
            q = filtrer_lieu(q.join(BarVente, BarCredit.vente_id == BarVente.id), BarVente.lieu, lieu)
        return q

    all_credits = _credits_q().all()
    total_du        = sum(float(c.montant_du)        for c in all_credits)
    total_rembourse = sum(float(c.montant_rembourse) for c in all_credits)
    solde_total     = sum(float(c.solde)             for c in all_credits)
    nb_ouvertes = sum(1 for c in all_credits if c.statut in ("OUVERT", "EN_RETARD"))
    nb_soldes   = sum(1 for c in all_credits if c.statut == "SOLDE")

    _q_rembs = db.query(BarRemboursement).filter(
        BarRemboursement.date_remb >= dt_debut,
        BarRemboursement.date_remb <= dt_fin,
    )
    if lieu:
        _q_rembs = filtrer_lieu(
            _q_rembs.join(BarCredit, BarRemboursement.credit_id == BarCredit.id)
                    .join(BarVente, BarCredit.vente_id == BarVente.id),
            BarVente.lieu, lieu)
    rembs_periode = _q_rembs.all()
    rembs_periode_total = sum(float(r.montant) for r in rembs_periode)

    rembs_par_jour: dict = {}
    for r in rembs_periode:
        k = r.date_remb.astimezone(HAITI_TZ).date().isoformat()
        rembs_par_jour[k] = rembs_par_jour.get(k, 0.0) + float(r.montant)
    rembs_par_jour_list = [{"date": k, "montant": v} for k, v in sorted(rembs_par_jour.items())]

    # par_client : crédits créés dans la période sélectionnée
    credits_periode = _credits_q().filter(
        BarCredit.date_creation >= dt_debut,
        BarCredit.date_creation <= dt_fin,
    ).all()
    par_client: dict = {}
    for c in credits_periode:
        k = c.client_nom or "Client inconnu"
        if k not in par_client:
            par_client[k] = {"client": k, "montant_du": 0.0, "rembourse": 0.0, "solde": 0.0, "nb": 0, "statut": "SOLDE"}
        par_client[k]["montant_du"] += float(c.montant_du)
        par_client[k]["rembourse"]  += float(c.montant_rembourse)
        par_client[k]["solde"]      += float(c.solde)
        par_client[k]["nb"]         += 1
        if c.statut != "SOLDE":
            par_client[k]["statut"] = "OUVERT"
    par_client_list = sorted(par_client.values(), key=lambda x: x["solde"], reverse=True)

    heure_fmt = "%H:%M" if is_single else "%d/%m %H:%M"
    return {
        "meta": {
            "date_debut":  d_debut.isoformat(),
            "date_fin":    d_fin.isoformat(),
            "nb_jours":    nb_jours,
            "is_single":   is_single,
            "lieu":        lieu,
            "departement": DEPARTEMENT_LIBELLE.get(lieu, "Bar Devant + Bar Piscine"),
        },
        "kpis": {
            "ca_jour":     ca,
            "cash_jour":   cash,
            "cash_usd":    round(cash_usd, 2),
            "credit_jour": credit,
            "nb_ventes":   len(ventes),
            "ca_hier":     ca_prev,
        },
        "par_periode":  par_periode_list,
        "par_mode":     par_mode,
        "top_produits": [
            {"nom": p.nom, "total": float(p.total or 0), "quantite": int(p.quantite or 0)}
            for p in top_prods
        ],
        "par_caissier": sorted(par_caissier.values(), key=lambda x: x["total"], reverse=True),
        "recents": [
            {
                "heure":    r.date_heure.astimezone(HAITI_TZ).strftime(heure_fmt),
                "caissier": (r.caissier.nom + " " + r.caissier.prenom) if r.caissier else "—",
                "montant":  float(r.montant_total),
                "mode":     r.mode_paiement or "—",
                "ticket":   r.numero_ticket or "—",
                "statut":   r.statut or "—",
            }
            for r in ventes[:15]
        ],
        "dettes": {
            "total_du":        total_du,
            "total_rembourse": total_rembourse,
            "solde_total":     solde_total,
            "nb_ouvertes":     nb_ouvertes,
            "nb_soldes":       nb_soldes,
            "rembs_periode":   rembs_periode_total,
            "rembs_par_jour":  rembs_par_jour_list,
            "par_client":      par_client_list,
        },
    }


# ── Ventes : Manger / Boissons (analyse cuisine) ────────────────────

@router.get("/ventes/familles")
def ventes_par_famille(
    date_debut:    Optional[str] = None,
    date_fin:      Optional[str] = None,
    caissier_id:   Optional[int] = None,
    mode_paiement: Optional[str] = None,
    lieu:          Optional[str] = Depends(_dept),
    db: Session = Depends(get_db),
):
    """Ventes du bar séparées en MANGER (plats de la cuisine + articles
    classés « manger ») et BOISSONS : chiffre d'affaires, quantités, tickets
    (boissons seules / repas seuls / mixtes), panier moyen, heures et jours,
    articles, coût et marge des plats de la cuisine."""
    from datetime import timedelta
    from pos_service import famille_produit, famille_auto, FAMILLES
    today = today_haiti()
    try:    d1 = date_type.fromisoformat(date_debut) if date_debut else today
    except ValueError: d1 = today
    try:    d2 = date_type.fromisoformat(date_fin) if date_fin else today
    except ValueError: d2 = today
    if d2 < d1: d2 = d1
    dt1, _ = bounds_haiti(d1)
    _, dt2 = bounds_haiti(d2)

    q = (db.query(BarLigneVente, BarVente, BarProduit, CuisinePlat)
         .join(BarVente, BarVente.id == BarLigneVente.vente_id)
         .outerjoin(BarProduit, BarProduit.id == BarLigneVente.produit_id)
         .outerjoin(CuisinePlat, CuisinePlat.id == BarLigneVente.cuisine_plat_id)
         .filter(BarVente.date_heure >= dt1, BarVente.date_heure <= dt2, BarVente.statut != "ANNULEE"))
    q = filtrer_lieu(q, BarVente.lieu, lieu)
    if caissier_id:   q = q.filter(BarVente.caissier_id == caissier_id)
    if mode_paiement: q = q.filter(BarVente.mode_paiement == mode_paiement)
    rows = q.all()

    single = d1 == d2
    fam = {k: {"code": k, "libelle": l, "ca": 0.0, "quantite": 0.0, "nb_lignes": 0, "tickets": set()}
           for k, l in FAMILLES.items()}
    tickets: dict[int, set] = {}
    periodes: dict[str, dict] = {}
    heures = {h: {"heure": f"{h:02d}h", "MANGER": 0.0, "BOISSON": 0.0} for h in range(24)}
    articles: dict[tuple, dict] = {}
    cout_plats = ca_plats_cout = 0.0
    for l, v, p, plat in rows:
        if plat is not None:
            f, auto, source, nom, cle = "MANGER", True, "Cuisine", plat.nom, ("PLAT", plat.id)
        elif p is not None:
            f, auto, source, nom, cle = famille_produit(p), p.famille is None, "Bar", p.nom, ("PRODUIT", p.id)
        else:
            continue
        st, qte = float(l.sous_total or 0), float(l.quantite or 0)
        g = fam[f]
        g["ca"] += st; g["quantite"] += qte; g["nb_lignes"] += 1; g["tickets"].add(v.id)
        tickets.setdefault(v.id, set()).add(f)
        dh = v.date_heure.astimezone(HAITI_TZ)
        k = dh.strftime("%H") if single else dh.date().isoformat()
        per = periodes.setdefault(k, {"cle": k, "label": (k + "h") if single else dh.strftime("%d/%m"),
                                      "MANGER": 0.0, "BOISSON": 0.0})
        per[f] += st
        heures[dh.hour][f] += st
        a = articles.setdefault(cle, {"type": cle[0], "id": cle[1], "nom": nom, "source": source,
                                      "famille": f, "auto": auto, "quantite": 0.0, "ca": 0.0,
                                      "cout_unitaire": None, "categorie": (plat.categorie if plat else p.categorie)})
        a["quantite"] += qte; a["ca"] += st
        if plat is not None and plat.cout_estime is not None:
            a["cout_unitaire"] = float(plat.cout_estime)
            cout_plats += float(plat.cout_estime) * qte
            ca_plats_cout += st

    ca_tot = sum(g["ca"] for g in fam.values()) or 0.0
    nb_tk = {"BOISSON": 0, "MANGER": 0, "MIXTE": 0}
    for fs in tickets.values():
        nb_tk["MIXTE" if len(fs) > 1 else next(iter(fs))] += 1
    out_fam = {}
    for k, g in fam.items():
        n = len(g["tickets"])
        out_fam[k] = {"code": k, "libelle": g["libelle"], "ca": round(g["ca"], 2),
                      "quantite": round(g["quantite"], 3), "nb_lignes": g["nb_lignes"], "nb_tickets": n,
                      "part": round(g["ca"] / ca_tot * 100, 1) if ca_tot else 0.0,
                      "panier_moyen": round(g["ca"] / n, 2) if n else 0.0}
    arts = sorted(articles.values(), key=lambda a: -a["ca"])
    for a in arts:
        a["quantite"] = round(a["quantite"], 3); a["ca"] = round(a["ca"], 2)
        a["prix_moyen"] = round(a["ca"] / a["quantite"], 2) if a["quantite"] else 0.0
        if a["cout_unitaire"] is not None:
            a["marge"] = round(a["ca"] - a["cout_unitaire"] * a["quantite"], 2)
    pointe = max(heures.values(), key=lambda h: h["MANGER"]) if any(h["MANGER"] for h in heures.values()) else None
    return {
        "periode": {"debut": d1.isoformat(), "fin": d2.isoformat(), "jour_unique": single},
        "lieu": lieu, "departement": DEPARTEMENT_LIBELLE.get(lieu, "Bar Devant + Bar Piscine"),
        "total": round(ca_tot, 2),
        "familles": out_fam,
        "tickets": {"boissons_seules": nb_tk["BOISSON"], "repas_seuls": nb_tk["MANGER"],
                    "mixtes": nb_tk["MIXTE"], "total": len(tickets),
                    "taux_repas": round((nb_tk["MANGER"] + nb_tk["MIXTE"]) / len(tickets) * 100, 1) if tickets else 0.0},
        "par_periode": [periodes[k] for k in sorted(periodes)],
        "par_heure": [h for h in heures.values() if h["MANGER"] or h["BOISSON"]],
        "heure_pointe_manger": pointe["heure"] if pointe else None,
        "cuisine": {"ca_plats_avec_cout": round(ca_plats_cout, 2), "cout_estime": round(cout_plats, 2),
                    "marge_estimee": round(ca_plats_cout - cout_plats, 2),
                    "taux_marge": round((ca_plats_cout - cout_plats) / ca_plats_cout * 100, 1) if ca_plats_cout else None},
        "top_manger":  [a for a in arts if a["famille"] == "MANGER"][:8],
        "top_boisson": [a for a in arts if a["famille"] == "BOISSON"][:8],
        "articles": arts,
    }


class FamilleIn(BaseModel):
    famille: Optional[str] = None   # MANGER | BOISSON | vide = automatique


@router.put("/produits/{produit_id}/famille")
def classer_produit_famille(produit_id: int, data: FamilleIn, db: Session = Depends(get_db)):
    """Corrige le classement Manger / Boissons d'un article du bar (vide =
    retour au classement automatique)."""
    from pos_service import famille_produit, FAMILLES
    p = db.get(BarProduit, produit_id)
    if not p:
        raise HTTPException(404, "Article introuvable.")
    f = (data.famille or "").strip().upper() or None
    if f and f not in FAMILLES:
        raise HTTPException(422, "Famille : MANGER, BOISSON ou vide (automatique).")
    p.famille = f
    db.commit()
    return {"id": p.id, "nom": p.nom, "famille": famille_produit(p), "auto": p.famille is None}


@router.get("/ventes/{vente_id}")
def detail_vente(vente_id: int, db: Session = Depends(get_db)):
    v = db.query(BarVente).filter_by(id=vente_id).first()
    if not v:
        raise HTTPException(404, "Vente introuvable")
    return {
        "id":              v.id,
        "numero_ticket":   v.numero_ticket,
        "date_heure":      v.date_heure.isoformat(),
        "montant_total":   float(v.montant_total),
        "montant_paye":    float(v.montant_paye),
        "montant_restant": float(v.montant_restant),
        "mode_paiement":   v.mode_paiement,
        "statut":          v.statut,
        "client_nom":      v.client_nom,
        "caissier_id":     v.caissier_id,
        "lignes": [
            {
                "produit_id":              l.produit_id,
                "cuisine_plat_id":         l.cuisine_plat_id,
                "produit_nom":             (
                    l.produit.nom        if l.produit       else
                    l.cuisine_plat.nom   if l.cuisine_plat  else "—"
                ),
                "quantite":                float(l.quantite),
                "prix_unitaire_applique":  float(l.prix_unitaire_applique),
                "sous_total":              float(l.sous_total),
            }
            for l in v.lignes
        ],
    }


@router.put("/ventes/{vente_id}/annuler")
def annuler_vente_route(vente_id: int, request: Request, db: Session = Depends(get_db)):
    try:
        vente = _annuler(vente_id, db, utilisateur_id=_uid(request))
    except ValueError as e:
        raise HTTPException(422, str(e))
    return {"ok": True, "statut": vente.statut}


@router.put("/ventes/{vente_id}/payer")
def payer_vente_credit(vente_id: int, request: Request, db: Session = Depends(get_db)):
    """Marquer une vente CREDIT_EN_COURS comme entièrement payée."""
    vente = db.query(BarVente).filter_by(id=vente_id).first()
    if not vente:
        raise HTTPException(404, "Vente introuvable")
    if vente.statut != "CREDIT_EN_COURS":
        raise HTTPException(422, f"La vente est déjà '{vente.statut}' — seules les ventes CREDIT_EN_COURS peuvent être soldées.")

    montant_encaisse = Decimal(str(vente.montant_restant))
    vente.montant_paye    = vente.montant_total
    vente.montant_restant = Decimal("0")
    vente.statut          = "PAYEE"

    # Solder aussi le BarCredit associé si existant
    credit = db.query(BarCredit).filter_by(vente_id=vente_id).first()
    if credit and credit.statut != "SOLDE":
        credit.montant_rembourse = credit.montant_du
        credit.solde             = Decimal("0")
        credit.statut            = "SOLDE"
        if montant_encaisse > 0:
            # Journal du cash reçu — indispensable pour que le compteur de
            # cash de la session caissière du jour reflète ce paiement, quelle
            # que soit la date de la vente d'origine (crédit vendu un autre
            # jour). Voir _cash_remboursements_collectes (caisse_routes.py).
            db.add(BarRemboursement(
                credit_id      = credit.id,
                montant        = montant_encaisse,
                utilisateur_id = _uid(request),
                notes          = "Règlement complet du crédit (bouton Payer)",
            ))

    db.commit()
    return {
        "ok":              True,
        "statut":          vente.statut,
        "montant_encaisse": float(montant_encaisse),
        "montant_total":   float(vente.montant_total),
    }


# ══════════════════════════════════════════════════════════════════
# COMMANDES
# ══════════════════════════════════════════════════════════════════

@router.get("/commandes/{commande_id}")
def get_commande(commande_id: int, db: Session = Depends(get_db)):
    cmd = db.query(BarCommande).filter_by(id=commande_id).first()
    if not cmd:
        raise HTTPException(404, "Commande introuvable")
    return {
        "id":             cmd.id,
        "numero_table":   cmd.numero_table,
        "client":         cmd.client,
        "statut":         cmd.statut,
        "date_ouverture": cmd.date_ouverture.isoformat(),
        "lignes": [
            {
                "id":            l.id,
                "produit_id":    l.produit_id,
                "produit_nom":   l.produit.nom if l.produit else f"Produit#{l.produit_id}",
                "quantite":      float(l.quantite),
                "notes":         l.notes,
                "prix_unitaire": float(prix_actif(l.produit_id, db) or 0),
                "sous_total":    float(l.quantite) * float(prix_actif(l.produit_id, db) or 0),
            }
            for l in cmd.lignes
        ],
    }


@router.get("/commandes")
def liste_commandes(
    statut: Optional[str] = None,
    db: Session = Depends(get_db),
):
    q = db.query(BarCommande)
    if statut:
        q = q.filter(BarCommande.statut == statut.upper())
    else:
        q = q.filter(BarCommande.statut.notin_(["ENCAISSEE", "ANNULEE"]))
    cmds = q.order_by(BarCommande.date_ouverture.desc()).all()

    return [
        {
            "id":             c.id,
            "numero_table":   c.numero_table,
            "client":         c.client,
            "statut":         c.statut,
            "caissier_id":    c.caissier_id,
            "date_ouverture": c.date_ouverture.isoformat(),
            "nb_lignes":      len(c.lignes),
            "total_estime":   sum(
                float(l.quantite) * float(prix_actif(l.produit_id, db) or 0)
                for l in c.lignes
            ),
        }
        for c in cmds
    ]


@router.post("/commandes", status_code=201)
def creer_commande(data: CommandeIn, request: Request, db: Session = Depends(get_db)):
    cmd = BarCommande(
        numero_table = data.numero_table,
        client       = data.client,
        caissier_id  = data.caissier_id,
    )
    db.add(cmd)
    db.flush()

    for l in data.lignes:
        p = db.query(BarProduit).filter_by(id=l.produit_id, actif=True).first()
        if not p:
            db.rollback()
            raise HTTPException(404, f"Produit #{l.produit_id} introuvable")
        db.add(BarLigneCommande(
            commande_id = cmd.id,
            produit_id  = l.produit_id,
            quantite    = l.quantite,
            notes       = l.notes,
        ))

    db.commit()
    db.refresh(cmd)
    return {"id": cmd.id, "statut": cmd.statut}


@router.put("/commandes/{commande_id}")
def modifier_commande(commande_id: int, data: CommandeIn, db: Session = Depends(get_db)):
    cmd = db.query(BarCommande).filter_by(id=commande_id).first()
    if not cmd:
        raise HTTPException(404, "Commande introuvable")
    if cmd.statut in ("ENCAISSEE", "ANNULEE"):
        raise HTTPException(422, f"Commande déjà {cmd.statut.lower()}")

    cmd.numero_table = data.numero_table
    cmd.client       = data.client

    # Remplace les lignes
    for l in cmd.lignes:
        db.delete(l)
    db.flush()

    for l in data.lignes:
        db.add(BarLigneCommande(
            commande_id = cmd.id,
            produit_id  = l.produit_id,
            quantite    = l.quantite,
            notes       = l.notes,
        ))

    from datetime import datetime, timezone
    cmd.date_modification = datetime.now(tz=timezone.utc)
    db.commit()
    return {"ok": True}


@router.post("/commandes/{commande_id}/lignes", status_code=201)
def ajouter_ligne_commande(commande_id: int, data: AjoutLigneIn, db: Session = Depends(get_db)):
    cmd = db.query(BarCommande).filter_by(id=commande_id).first()
    if not cmd:
        raise HTTPException(404, "Commande introuvable")
    if cmd.statut in ("ENCAISSEE", "ANNULEE"):
        raise HTTPException(422, f"Commande déjà {cmd.statut.lower()}")
    p = db.query(BarProduit).filter_by(id=data.produit_id, actif=True).first()
    if not p:
        raise HTTPException(404, f"Produit #{data.produit_id} introuvable")
    existing = next((l for l in cmd.lignes if l.produit_id == data.produit_id), None)
    if existing:
        existing.quantite = float(existing.quantite) + data.quantite
    else:
        db.add(BarLigneCommande(commande_id=cmd.id, produit_id=data.produit_id, quantite=data.quantite))
    cmd.date_modification = datetime.now(tz=timezone.utc)
    db.commit()
    return {"ok": True}


@router.delete("/commandes/{commande_id}/lignes/{ligne_id}")
def retirer_ligne_commande(commande_id: int, ligne_id: int, db: Session = Depends(get_db)):
    cmd = db.query(BarCommande).filter_by(id=commande_id).first()
    if not cmd:
        raise HTTPException(404, "Commande introuvable")
    if cmd.statut in ("ENCAISSEE", "ANNULEE"):
        raise HTTPException(422, f"Commande déjà {cmd.statut.lower()}")
    ligne = db.query(BarLigneCommande).filter_by(id=ligne_id, commande_id=commande_id).first()
    if not ligne:
        raise HTTPException(404, "Article introuvable")
    db.delete(ligne)
    cmd.date_modification = datetime.now(tz=timezone.utc)
    db.commit()
    return {"ok": True}


@router.delete("/commandes/{commande_id}")
def liberer_commande(commande_id: int, db: Session = Depends(get_db)):
    cmd = db.query(BarCommande).filter_by(id=commande_id).first()
    if not cmd:
        raise HTTPException(404, "Commande introuvable")
    if cmd.statut in ("ENCAISSEE", "ANNULEE"):
        raise HTTPException(422, f"Table déjà {cmd.statut.lower()}")
    cmd.statut = "ANNULEE"
    db.commit()
    return {"ok": True}


@router.put("/commandes/{commande_id}/encaisser")
def encaisser_commande_route(
    commande_id: int,
    data: EncaisserCommandeIn,
    request: Request,
    lieu_ecran: Optional[str] = Depends(_dept),
    db: Session = Depends(get_db),
):
    payload = data.dict()
    if not payload.get("lieu"):
        payload["lieu"] = lieu_ecran
    try:
        vente = _enc_commande(commande_id, payload, db, utilisateur_id=_uid(request))
    except ValueError as e:
        raise HTTPException(422, str(e))
    return {
        "vente_id":        vente.id,
        "numero_ticket":   vente.numero_ticket,
        "montant_total":   float(vente.montant_total),
        "montant_paye":    float(vente.montant_paye),
        "montant_restant": float(vente.montant_restant),
        "mode_paiement":   vente.mode_paiement,
        "statut":          vente.statut,
        "client_nom":      vente.client_nom,
        "date_heure":      vente.date_heure.isoformat() if vente.date_heure else None,
        "lignes": [
            {
                "produit_nom":   l.produit.nom if l.produit else f"#{l.produit_id}",
                "quantite":      float(l.quantite),
                "prix_unitaire": float(l.prix_unitaire_applique),
                "sous_total":    float(l.sous_total),
            }
            for l in vente.lignes
        ],
    }


# ══════════════════════════════════════════════════════════════════
# CRÉDITS
# ══════════════════════════════════════════════════════════════════

@router.get("/credits")
def liste_credits(
    statut:      Optional[str] = None,
    caissier_id: Optional[int] = None,
    lieu:        Optional[str] = Depends(_dept),
    db: Session = Depends(get_db),
):
    q = db.query(BarCredit)
    if statut:
        q = q.filter(BarCredit.statut == statut.upper())
    if caissier_id or lieu:
        q = q.join(BarVente, BarCredit.vente_id == BarVente.id)
    if caissier_id:
        q = q.filter(BarVente.caissier_id == caissier_id)
    q = filtrer_lieu(q, BarVente.lieu, lieu) if lieu else q
    credits = q.order_by(BarCredit.date_creation.desc()).all()

    return [
        {
            "id":               c.id,
            "vente_id":         c.vente_id,
            "client_nom":       c.client_nom,
            "client_contact":   c.client_contact,
            "client_nif":       c.client_nif,
            "montant_du":       float(c.montant_du),
            "montant_rembourse":float(c.montant_rembourse),
            "solde":            float(c.solde),
            "statut":           c.statut,
            "date_creation":    c.date_creation.isoformat(),
            "date_echeance":    str(c.date_echeance) if c.date_echeance else None,
            "nb_remboursements": len(c.remboursements),
            "caissier_id":      c.vente.caissier_id if c.vente else None,
            "lieu":             lieu_de(c.vente.lieu if c.vente else None),
        }
        for c in credits
    ]


@router.get("/credits/{credit_id}")
def detail_credit(credit_id: int, db: Session = Depends(get_db)):
    credit = db.query(BarCredit).filter_by(id=credit_id).first()
    if not credit:
        raise HTTPException(404, "Crédit introuvable")
    rembs = sorted(credit.remboursements, key=lambda r: r.date_remb or datetime.min, reverse=True)
    return {
        "id":                credit.id,
        "vente_id":          credit.vente_id,
        "client_nom":        credit.client_nom,
        "client_contact":    credit.client_contact,
        "client_nif":        credit.client_nif,
        "montant_du":        float(credit.montant_du),
        "montant_rembourse": float(credit.montant_rembourse),
        "solde":             float(credit.solde),
        "statut":            credit.statut,
        "date_creation":     credit.date_creation.isoformat(),
        "date_echeance":     str(credit.date_echeance) if credit.date_echeance else None,
        "caissier_id":       credit.vente.caissier_id if credit.vente else None,
        "remboursements": [
            {
                "id":      r.id,
                "montant": float(r.montant),
                "date":    r.date_remb.isoformat() if r.date_remb else None,
                "notes":   r.notes,
            }
            for r in rembs
        ],
    }


@router.put("/credits/{credit_id}")
def modifier_credit(credit_id: int, data: ModifierCreditIn, db: Session = Depends(get_db)):
    credit = db.query(BarCredit).filter_by(id=credit_id).first()
    if not credit:
        raise HTTPException(404, "Crédit introuvable")
    if data.client_nom     is not None: credit.client_nom     = data.client_nom
    if data.client_contact is not None: credit.client_contact = data.client_contact
    if data.client_nif     is not None: credit.client_nif     = data.client_nif
    if data.date_echeance  is not None:
        from datetime import date as date_type
        try:
            credit.date_echeance = date_type.fromisoformat(data.date_echeance)
        except ValueError:
            raise HTTPException(422, "date_echeance invalide (format attendu : YYYY-MM-DD)")
    if data.statut is not None:
        if data.statut.upper() not in ("OUVERT", "SOLDE", "EN_RETARD"):
            raise HTTPException(422, "statut invalide — valeurs acceptées : OUVERT, SOLDE, EN_RETARD")
        credit.statut = data.statut.upper()
    db.commit()
    return {"ok": True, "id": credit.id, "statut": credit.statut}


@router.post("/credits/{credit_id}/remboursement", status_code=201)
def enregistrer_remboursement(
    credit_id: int,
    data: RemboursementIn,
    request: Request,
    db: Session = Depends(get_db),
):
    credit = db.query(BarCredit).filter_by(id=credit_id).first()
    if not credit:
        raise HTTPException(404, "Crédit introuvable")
    if credit.statut == "SOLDE":
        raise HTTPException(422, "Ce crédit est déjà soldé.")

    import devise as dv
    dev, taux = dv.valider_devise(data.devise, data.taux_change, db)
    montant_devise = Decimal(str(data.montant))
    montant = dv.en_gourdes(dev, montant_devise, taux)   # ce qui réduit la dette (gourdes)
    if montant > credit.solde + (Decimal("0.5") if dev == "USD" else 0):
        raise HTTPException(422, f"Montant ({montant} G) supérieur au solde ({credit.solde} G).")
    montant = min(montant, Decimal(str(credit.solde)))

    remb = BarRemboursement(
        credit_id      = credit_id,
        montant        = montant,
        devise         = dev,
        montant_devise = montant_devise,
        taux_change    = taux,
        utilisateur_id = _uid(request),
        notes          = data.notes,
    )
    db.add(remb)

    credit.montant_rembourse += montant
    credit.solde             -= montant
    if credit.solde <= 0:
        credit.solde  = Decimal("0")
        credit.statut = "SOLDE"

    # Mettre à jour la vente associée (partiel ou total)
    vente = db.query(BarVente).filter_by(id=credit.vente_id).first()
    if vente:
        paye    = Decimal(str(vente.montant_paye))    + montant
        restant = Decimal(str(vente.montant_restant)) - montant
        vente.montant_paye    = min(Decimal(str(vente.montant_total)), paye)
        vente.montant_restant = max(Decimal("0"), restant)
        if credit.statut == "SOLDE":
            vente.montant_restant = Decimal("0")
            vente.montant_paye    = vente.montant_total
            vente.statut          = "PAYEE"

    db.commit()
    return {
        "remboursement_id": remb.id,
        "solde_restant":    float(credit.solde),
        "credit_statut":    credit.statut,
    }


@router.get("/credits/{credit_id}/remboursements")
def historique_remboursements(credit_id: int, db: Session = Depends(get_db)):
    credit = db.query(BarCredit).filter_by(id=credit_id).first()
    if not credit:
        raise HTTPException(404, "Crédit introuvable")
    rembs = sorted(credit.remboursements, key=lambda r: r.date_remb or datetime.min, reverse=True)
    return {
        "credit_id":      credit_id,
        "client_nom":     credit.client_nom,
        "montant_du":     float(credit.montant_du),
        "solde":          float(credit.solde),
        "statut":         credit.statut,
        "remboursements": [
            {
                "id":      r.id,
                "montant": float(r.montant),
                "date":    r.date_remb.isoformat() if r.date_remb else None,
                "notes":   r.notes,
            }
            for r in rembs
        ],
    }


# ══════════════════════════════════════════════════════════════════
# PAIE EMPLOYÉS BAR
# ══════════════════════════════════════════════════════════════════

@router.get("/paiements-employes")
def liste_paiements_employes(lieu: Optional[str] = Depends(_dept), db: Session = Depends(get_db)):
    paiements = (
        filtrer_lieu(db.query(BarPaiementEmploye), BarPaiementEmploye.lieu, lieu)
        .order_by(BarPaiementEmploye.date_paiement.desc())
        .limit(200)
        .all()
    )
    return [
        {
            "id":            p.id,
            "employe_id":    p.employe_id,
            "employe_nom":   (p.employe.prenom + " " + p.employe.nom) if p.employe else str(p.employe_id),
            "montant":       float(p.montant),
            "type_paiement": p.type_paiement,
            "mode":          p.mode,
            "date_paiement": p.date_paiement.isoformat(),
            "periode_debut": str(p.periode_debut) if p.periode_debut else None,
            "periode_fin":   str(p.periode_fin)   if p.periode_fin   else None,
            "notes":         p.notes,
            "lieu":          lieu_de(p.lieu),
        }
        for p in paiements
    ]


@router.post("/paiements-employes", status_code=201)
def creer_paiement_employe(data: PaiementEmployeIn, request: Request,
                           lieu_ecran: Optional[str] = Depends(_dept),
                           db: Session = Depends(get_db)):
    emp = db.query(Employe).filter_by(id=data.employe_id, actif=True).first()
    if not emp:
        raise HTTPException(404, "Employé introuvable ou inactif")
    try:
        lieu_paie = normaliser_lieu(data.lieu) or lieu_ecran
    except ValueError as e:
        raise HTTPException(422, str(e))

    p = BarPaiementEmploye(
        employe_id     = data.employe_id,
        montant        = data.montant,
        type_paiement  = data.type_paiement,
        mode           = data.mode,
        periode_debut  = data.periode_debut,
        periode_fin    = data.periode_fin,
        utilisateur_id = _uid(request),
        notes          = data.notes,
        lieu           = lieu_paie,
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    return {"id": p.id, "montant": float(p.montant), "lieu": lieu_de(p.lieu)}


@router.get("/paiements-employes/{employe_id}")
def historique_paiements_employe(employe_id: int, lieu: Optional[str] = Depends(_dept), db: Session = Depends(get_db)):
    emp = db.query(Employe).filter_by(id=employe_id).first()
    if not emp:
        raise HTTPException(404, "Employé introuvable")

    paiements = (
        filtrer_lieu(db.query(BarPaiementEmploye), BarPaiementEmploye.lieu, lieu)
        .filter(BarPaiementEmploye.employe_id == employe_id)
        .order_by(BarPaiementEmploye.date_paiement.desc())
        .all()
    )
    return {
        "employe": {
            "id":    emp.id,
            "nom":   emp.prenom + " " + emp.nom,
            "poste": emp.poste,
        },
        "total_verse": float(sum(p.montant for p in paiements)),
        "paiements": [
            {
                "id":            p.id,
                "montant":       float(p.montant),
                "type_paiement": p.type_paiement,
                "mode":          p.mode,
                "date_paiement": p.date_paiement.isoformat(),
                "notes":         p.notes,
            }
            for p in paiements
        ],
    }


# ══════════════════════════════════════════════════════════════════
# STATISTIQUES & RENTABILITÉ
# ══════════════════════════════════════════════════════════════════

def _periode_precedente(date_debut: date_type, date_fin: date_type, db: Session, lieu: Optional[str] = None) -> dict:
    """Résumé CA/COGS/bénéfice/marge de la période précédente de durée égale,
    immédiatement avant date_debut — pour les badges de comparaison ▲/▼."""
    from datetime import timedelta
    nb_jours   = (date_fin - date_debut).days + 1
    prev_fin   = date_debut - timedelta(days=1)
    prev_debut = prev_fin - timedelta(days=nb_jours - 1)
    prev       = stats_bar(prev_debut, prev_fin, db, lieu=lieu)
    return {
        "periode":       prev["periode"],
        "ca_total":      prev["ca_total"],
        "cogs_total":    prev["cogs_total"],
        "benefice_net":  prev["benefice_net"],
        "marge_globale": prev["marge_globale"],
        "nb_ventes":     prev["nb_ventes"],
    }


@router.get("/stats")
def statistiques_bar(
    date_debut: date_type = Query(default=None),
    date_fin:   date_type = Query(default=None),
    lieu:       Optional[str] = Depends(_dept),
    db: Session = Depends(get_db),
):
    """CA, bénéfice, COGS, top produits sur la période (données réelles uniquement)."""
    from datetime import date as dt
    today = today_haiti()
    if not date_debut:
        date_debut = today.replace(day=1)
    if not date_fin:
        date_fin = today

    data = stats_bar(date_debut, date_fin, db, lieu=lieu)
    data["precedent"] = _periode_precedente(date_debut, date_fin, db, lieu=lieu)
    data["lieu"] = lieu
    return data


@router.get("/benefices")
def benefices_detail(
    date_debut: date_type = Query(default=None),
    date_fin:   date_type = Query(default=None),
    lieu:       Optional[str] = Depends(_dept),
    db: Session = Depends(get_db),
):
    """Bénéfices détaillés par produit et catégorie, avec CMUP réel."""
    from datetime import date as dt
    today = today_haiti()
    if not date_debut:
        date_debut = today.replace(day=1)
    if not date_fin:
        date_fin = today

    data = stats_bar(date_debut, date_fin, db, lieu=lieu)

    # Regroupement par catégorie
    par_categorie: dict = {}
    for p in data["par_produit"]:
        cat = p["categorie"] or "Autre"
        if cat not in par_categorie:
            par_categorie[cat] = {"categorie": cat, "ca": 0.0, "cogs": 0.0, "benefice": 0.0}
        par_categorie[cat]["ca"]       += p["ca"]
        par_categorie[cat]["cogs"]     += p["cogs"]
        par_categorie[cat]["benefice"] += p["benefice"]

    return {
        **data,
        "par_categorie": list(par_categorie.values()),
        "precedent": _periode_precedente(date_debut, date_fin, db, lieu=lieu),
        "lieu": lieu,
    }


# ══════════════════════════════════════════════════════════════════
# RENFLOUEMENT CAISSE BAR
# ══════════════════════════════════════════════════════════════════

def _renflouement_dict_bar(r: RenflouementDepartement) -> dict:
    return {
        "id":                r.id,
        "montant":           float(r.montant),
        "source":            r.source,
        "date_renflouement": r.date_renflouement.isoformat() if r.date_renflouement else None,
        "enregistre_par":    r.enregistre_par.nom_complet if r.enregistre_par else None,
        "notes":             r.notes,
    }


@router.get("/renflouements")
def lister_renflouements_bar(
    date_debut: Optional[str] = Query(default=None),
    date_fin:   Optional[str] = Query(default=None),
    limit: int = Query(50, le=200),
    lieu: Optional[str] = Depends(_dept),
    db: Session = Depends(get_db),
):
    q = db.query(RenflouementDepartement).filter(RenflouementDepartement.departement == _renfl_departement(lieu))
    if date_debut:
        dt, _ = bounds_haiti(date_type.fromisoformat(date_debut))
        q     = q.filter(RenflouementDepartement.date_renflouement >= dt)
    if date_fin:
        _, dt = bounds_haiti(date_type.fromisoformat(date_fin))
        q     = q.filter(RenflouementDepartement.date_renflouement <= dt)
    rows = q.order_by(RenflouementDepartement.date_renflouement.desc()).limit(limit).all()
    return {"renflouements": [_renflouement_dict_bar(r) for r in rows]}


@router.post("/renflouements", status_code=201)
def creer_renflouement_bar(
    data: dict, db: Session = Depends(get_db),
    lieu: Optional[str] = Depends(_dept),
    _user: Utilisateur = Depends(_require_pdg_ou_admin_pos),
):
    montant = float(data.get("montant") or 0)
    if montant <= 0:
        raise HTTPException(400, "Le montant doit être positif.")
    if data.get("lieu"):
        try:
            lieu = normaliser_lieu(data.get("lieu"))
        except ValueError as e:
            raise HTTPException(422, str(e))
    departement = _renfl_departement(lieu)
    r = RenflouementDepartement(
        departement=departement,
        montant=montant,
        source=(data.get("source") or "").strip() or None,
        notes=(data.get("notes") or "").strip() or None,
        enregistre_par_id=_user.id,
    )
    db.add(r)
    from notifications_service import creer_notification
    creer_notification(
        db, module="pos", type_="renflouement_departement",
        titre=f"Renflouement Caisse {'Piscine' if departement == 'PISCINE' else 'Bar'} — {montant:,.2f} G",
        message=(data.get("source") or "Source non précisée"),
        lien="piscine-grande-caisse" if departement == "PISCINE" else "pos-grande-caisse",
        dedupe_minutes=None,
    )
    db.commit(); db.refresh(r)
    return _renflouement_dict_bar(r)


# ══════════════════════════════════════════════════════════════════
# GRANDE CAISSE — tableau de bord financier consolidé
# ══════════════════════════════════════════════════════════════════

@router.get("/grande-caisse")
def grande_caisse(
    date_debut:  date_type    = Query(default=None),
    date_fin:    date_type    = Query(default=None),
    produit_id:  Optional[int] = Query(default=None),
    categorie:   Optional[str] = Query(default=None),
    lieu:        Optional[str] = Depends(_dept),
    db: Session = Depends(get_db),
):
    """
    Dashboard financier consolidé :
    coût réel des achats confirmés vs CA ventes sur la période.
    Bénéfice brut = ventes - achats.  Bénéfice net = brut - paie - dépenses.
    `lieu` : caisse d'un seul département (DEVANT = Bar, PISCINE = Piscine).
    """
    today = today_haiti()
    if not date_debut:
        date_debut = today.replace(day=1)
    if not date_fin:
        date_fin = today

    dt_debut, _ = bounds_haiti(date_debut)
    _, dt_fin   = bounds_haiti(date_fin)

    def _d(v) -> Decimal:
        return Decimal(str(v)) if v is not None else Decimal("0")

    # ── Achats bar confirmés sur la période ───────────────────────
    q_achats = (
        db.query(BarAchat)
        .filter(
            BarAchat.date_achat >= dt_debut,
            BarAchat.date_achat <= dt_fin,
            BarAchat.statut == "CONFIRME",
            BarAchat.produit_id.isnot(None),
        )
    )
    q_achats = filtrer_lieu(q_achats, BarAchat.lieu, lieu)
    if produit_id:
        q_achats = q_achats.filter(BarAchat.produit_id == produit_id)
    if categorie:
        q_achats = q_achats.join(BarProduit, BarAchat.produit_id == BarProduit.id)\
                            .filter(BarProduit.categorie == categorie)

    achats = q_achats.all()

    # ── Ventes bar non annulées sur la période ────────────────────
    q_lignes = (
        db.query(BarLigneVente)
        .join(BarVente)
        .filter(
            BarVente.statut != "ANNULEE",
            BarVente.date_heure >= dt_debut,
            BarVente.date_heure <= dt_fin,
        )
    )
    q_lignes = filtrer_lieu(q_lignes, BarVente.lieu, lieu)
    if produit_id:
        q_lignes = q_lignes.filter(BarLigneVente.produit_id == produit_id)
    if categorie:
        q_lignes = q_lignes.join(BarProduit, BarLigneVente.produit_id == BarProduit.id)\
                            .filter(BarProduit.categorie == categorie)

    lignes_ventes = q_lignes.all()

    # ── Paie bar sur la période ───────────────────────────────────
    paie_total = _d(
        filtrer_lieu(db.query(func.sum(BarPaiementEmploye.montant))
        .filter(
            BarPaiementEmploye.date_paiement >= dt_debut.date(),
            BarPaiementEmploye.date_paiement <= dt_fin.date(),
        ), BarPaiementEmploye.lieu, lieu)
        .scalar()
    )

    # ── Dépenses opérationnelles du (des) département(s) ─────────
    q_dep = db.query(BarDepense).filter(
        BarDepense.date_depense >= dt_debut, BarDepense.date_depense <= dt_fin,
    )
    if lieu:
        q_dep = q_dep.filter(BarDepense.lieu == lieu)
    depenses_rows = q_dep.all()
    depenses_total = sum((_d(d.montant) for d in depenses_rows), Decimal("0"))

    # ── Agrégation achats ─────────────────────────────────────────
    achats_cout_total = Decimal("0")
    par_produit: dict[int, dict] = {}
    achats_detail = []

    for a in achats:
        total_dep        = sum(_d(d.montant) for d in a.depenses)
        cout_marchandise = _d(a.quantite) * _d(a.prix_achat_unitaire)
        cout_total       = cout_marchandise + total_dep
        achats_cout_total += cout_total

        pid  = a.produit_id
        nom  = a.bar_produit.nom        if a.bar_produit else str(pid)
        cat  = a.bar_produit.categorie  if a.bar_produit else ""

        if pid not in par_produit:
            par_produit[pid] = {
                "produit_id":  pid,
                "produit_nom": nom,
                "categorie":   cat or "Autre",
                "achats_cout": Decimal("0"),
                "qte_achetee": Decimal("0"),
                "ventes_ca":   Decimal("0"),
                "qte_vendue":  Decimal("0"),
            }
        par_produit[pid]["achats_cout"] += cout_total
        par_produit[pid]["qte_achetee"] += _d(a.quantite)

        achats_detail.append({
            "id":                  a.id,
            "produit_id":          pid,
            "produit_nom":         nom,
            "categorie":           cat or "Autre",
            "date_achat":          a.date_achat.isoformat(),
            "fournisseur":         a.fournisseur or "—",
            "quantite":            float(_d(a.quantite)),
            "prix_achat_unitaire": float(_d(a.prix_achat_unitaire)),
            "cout_marchandise":    float(cout_marchandise),
            "total_depenses":      float(total_dep),
            "cout_total":          float(cout_total),
            "statut":              a.statut,
        })

    # ── Agrégation ventes ─────────────────────────────────────────
    ventes_ca_total = Decimal("0")

    for lv in lignes_ventes:
        ca  = _d(lv.sous_total)
        # Clé unique : positif = bar_produit, négatif = cuisine_plat
        pid = lv.produit_id if lv.produit_id is not None else -(lv.cuisine_plat_id or 0)
        ventes_ca_total += ca

        if pid not in par_produit:
            par_produit[pid] = {
                "produit_id":  lv.produit_id,
                "produit_nom": (
                    lv.produit.nom      if lv.produit      else
                    lv.cuisine_plat.nom if lv.cuisine_plat else "—"
                ),
                "categorie":   lv.produit.categorie if lv.produit else "Cuisine",
                "achats_cout": Decimal("0"),
                "qte_achetee": Decimal("0"),
                "ventes_ca":   Decimal("0"),
                "qte_vendue":  Decimal("0"),
            }
        par_produit[pid]["ventes_ca"]  += ca
        par_produit[pid]["qte_vendue"] += _d(lv.quantite)

    # ── Synthèse par produit ──────────────────────────────────────
    produits_list = []
    for pp in par_produit.values():
        ben   = pp["ventes_ca"] - pp["achats_cout"]
        marge = (ben / pp["ventes_ca"] * 100).quantize(Decimal("0.01")) \
                if pp["ventes_ca"] > 0 else Decimal("0")
        produits_list.append({
            "produit_id":  pp["produit_id"],
            "produit_nom": pp["produit_nom"],
            "categorie":   pp["categorie"],
            "achats_cout": float(pp["achats_cout"]),
            "qte_achetee": float(pp["qte_achetee"]),
            "ventes_ca":   float(pp["ventes_ca"]),
            "qte_vendue":  float(pp["qte_vendue"]),
            "benefice":    float(ben),
            "marge_pct":   float(marge),
        })

    produits_list.sort(key=lambda x: x["ventes_ca"], reverse=True)

    benefice_brut = ventes_ca_total - achats_cout_total
    benefice_net  = benefice_brut - paie_total - depenses_total

    # ── Caisse Bar disponible : cash réellement encaissé (CASH/MIXTE +
    # crédits remboursés) + renflouements - achats confirmés - paie. Distinct
    # de "benefice_net" ci-dessus qui compte les ventes CRÉDIT non encore
    # encaissées comme si c'était du cash — voir _synthese_cash_institution
    # dans main.py pour la même logique au niveau de l'institution. ──
    # Note : la caisse Bar est un concept global, pas filtrable par produit
    # (un ticket encaissé mélange souvent plusieurs articles) — le filtre
    # produit_id/categorie de cet endpoint ne s'applique pas à ce bloc.
    q_bv_cash = filtrer_lieu(db.query(BarVente).filter(
        BarVente.statut != "ANNULEE",
        BarVente.date_heure >= dt_debut, BarVente.date_heure <= dt_fin,
    ), BarVente.lieu, lieu)
    _bv_cash = q_bv_cash.all()
    cash_ventes = sum(cash_vente(v)[0] for v in _bv_cash)
    cash_usd    = sum(cash_vente(v)[1] for v in _bv_cash)
    q_remb = db.query(BarRemboursement).filter(
        BarRemboursement.date_remb >= dt_debut, BarRemboursement.date_remb <= dt_fin,
    )
    if lieu:
        q_remb = filtrer_lieu(
            q_remb.join(BarCredit, BarRemboursement.credit_id == BarCredit.id)
                  .join(BarVente, BarCredit.vente_id == BarVente.id),
            BarVente.lieu, lieu)
    _rembs = q_remb.all()
    cash_remb = sum(float(r.montant) for r in _rembs if (r.devise or "HTG") != "USD")
    cash_usd += sum(float(r.montant_devise or 0) for r in _rembs if r.devise == "USD")
    _depts_renfl = [_renfl_departement(lieu)] if lieu else ["BAR", "PISCINE"]
    renflouements_periode = float(
        db.query(func.sum(RenflouementDepartement.montant))
        .filter(RenflouementDepartement.departement.in_(_depts_renfl),
                RenflouementDepartement.date_renflouement >= dt_debut,
                RenflouementDepartement.date_renflouement <= dt_fin)
        .scalar() or 0
    )
    caisse_disponible = round(
        cash_ventes + cash_remb + renflouements_periode
        - float(achats_cout_total) - float(paie_total) - float(depenses_total), 2)

    return {
        "periode":    {"debut": str(date_debut), "fin": str(date_fin)},
        "lieu":        lieu,
        "departement": DEPARTEMENT_LIBELLE.get(lieu, "Bar Devant + Bar Piscine"),
        "bar": {
            "achats_cout":   float(achats_cout_total),
            "ventes_ca":     float(ventes_ca_total),
            "paie":          float(paie_total),
            "depenses":      float(depenses_total),
            "benefice_brut": float(benefice_brut),
            "benefice_net":  float(benefice_net),
            "nb_achats":     len(achats),
            "nb_ventes":     sum(1 for lv in lignes_ventes),
        },
        "caisse": {
            "ventes_cash":    round(cash_ventes + cash_remb, 2),
            "achats":         float(achats_cout_total),
            "paie":           float(paie_total),
            "depenses":       float(depenses_total),
            "renflouements":  round(renflouements_periode, 2),
            "disponible":     caisse_disponible,
            # Dollars reçus (ventes + remboursements) — caisse USD séparée.
            "disponible_usd": round(cash_usd, 2),
        },
        "par_produit":   produits_list,
        "achats_detail": sorted(achats_detail, key=lambda x: x["date_achat"], reverse=True),
        "depenses_detail": [_bar_depense_dict(d) for d in sorted(depenses_rows, key=lambda d: d.date_depense, reverse=True)],
    }


# ══════════════════════════════════════════════════════════════════
# DÉPENSES BAR / PISCINE — sortent de la caisse du département
# ══════════════════════════════════════════════════════════════════

def _bar_depense_dict(d: BarDepense) -> dict:
    return {
        "id":           d.id,
        "lieu":         d.lieu,
        "departement":  DEPARTEMENT_LIBELLE.get(d.lieu, d.lieu),
        "description":  d.description,
        "categorie":    d.categorie,
        "montant":      float(d.montant),
        "date_depense": d.date_depense.isoformat() if d.date_depense else None,
        "fournisseur":  d.fournisseur,
        "notes":        d.notes,
        "enregistre_par": d.utilisateur.nom_complet if d.utilisateur else None,
    }


def _date_depense(d: Optional[date_type]) -> datetime:
    """Une date choisie est enregistrée à midi heure d'Haïti (jamais à
    cheval sur deux jours selon le fuseau) ; sans date : maintenant."""
    if not d:
        return datetime.now(tz=timezone.utc)
    return datetime.combine(d, time(12, 0), tzinfo=HAITI_TZ)


@router.get("/depenses")
def liste_depenses_bar(
    date_debut: Optional[date_type] = Query(default=None),
    date_fin:   Optional[date_type] = Query(default=None),
    categorie:  Optional[str] = Query(default=None),
    lieu:       Optional[str] = Depends(_dept),
    db: Session = Depends(get_db),
):
    """Dépenses du Bar (DEVANT) ou de la Piscine — total et par catégorie."""
    q = db.query(BarDepense)
    if lieu:
        q = q.filter(BarDepense.lieu == lieu)
    if date_debut:
        q = q.filter(BarDepense.date_depense >= bounds_haiti(date_debut)[0])
    if date_fin:
        q = q.filter(BarDepense.date_depense <= bounds_haiti(date_fin)[1])
    if categorie:
        q = q.filter(BarDepense.categorie == categorie)
    rows = q.order_by(BarDepense.date_depense.desc()).limit(1000).all()
    par_cat: dict[str, float] = {}
    for d in rows:
        k = d.categorie or "Autre"
        par_cat[k] = round(par_cat.get(k, 0.0) + float(d.montant), 2)
    return {
        "lieu":        lieu,
        "departement": DEPARTEMENT_LIBELLE.get(lieu, "Bar Devant + Bar Piscine"),
        "total":       round(sum(float(d.montant) for d in rows), 2),
        "nb":          len(rows),
        "par_categorie": [{"categorie": k, "montant": v} for k, v in sorted(par_cat.items(), key=lambda x: -x[1])],
        "depenses":    [_bar_depense_dict(d) for d in rows],
    }


def _lieu_depense(data: BarDepenseIn, lieu_ecran: Optional[str]) -> str:
    try:
        lieu = normaliser_lieu(data.lieu) or lieu_ecran
    except ValueError as e:
        raise HTTPException(422, str(e))
    if not lieu:
        raise HTTPException(422, "Précisez le département de la dépense (Bar ou Piscine).")
    return lieu


@router.post("/depenses", status_code=201)
def creer_depense_bar(
    data: BarDepenseIn, request: Request,
    lieu_ecran: Optional[str] = Depends(_dept),
    db: Session = Depends(get_db),
):
    if not data.description.strip():
        raise HTTPException(422, "Description requise.")
    lieu = _lieu_depense(data, lieu_ecran)
    d = BarDepense(
        lieu           = lieu,
        description    = data.description.strip(),
        categorie      = (data.categorie or "").strip() or None,
        montant        = Decimal(str(data.montant)),
        date_depense   = _date_depense(data.date_depense),
        fournisseur    = (data.fournisseur or "").strip() or None,
        notes          = (data.notes or "").strip() or None,
        utilisateur_id = _uid(request),
    )
    db.add(d)
    from notifications_service import creer_notification
    libelle = DEPARTEMENT_LIBELLE.get(lieu, lieu)
    creer_notification(
        db, module="pos", type_="depense_departement",
        titre=f"Dépense {libelle} — {float(d.montant):,.2f} G",
        message=d.description,
        lien="piscine-depenses" if lieu == "PISCINE" else "pos-depenses",
        dedupe_minutes=None,
    )
    db.commit(); db.refresh(d)
    return _bar_depense_dict(d)


@router.put("/depenses/{dep_id}")
def modifier_depense_bar(
    dep_id: int, data: BarDepenseIn,
    lieu_ecran: Optional[str] = Depends(_dept),
    db: Session = Depends(get_db),
):
    d = db.query(BarDepense).filter_by(id=dep_id).first()
    if not d:
        raise HTTPException(404, "Dépense introuvable.")
    if not data.description.strip():
        raise HTTPException(422, "Description requise.")
    d.lieu        = _lieu_depense(data, lieu_ecran or d.lieu)
    d.description = data.description.strip()
    d.categorie   = (data.categorie or "").strip() or None
    d.montant     = Decimal(str(data.montant))
    if data.date_depense:
        d.date_depense = _date_depense(data.date_depense)
    d.fournisseur = (data.fournisseur or "").strip() or None
    d.notes       = (data.notes or "").strip() or None
    db.commit(); db.refresh(d)
    return _bar_depense_dict(d)


@router.delete("/depenses/{dep_id}")
def supprimer_depense_bar(
    dep_id: int, db: Session = Depends(get_db),
    _user: Utilisateur = Depends(_require_pdg_ou_admin_pos),
):
    d = db.query(BarDepense).filter_by(id=dep_id).first()
    if not d:
        raise HTTPException(404, "Dépense introuvable.")
    db.delete(d)
    db.commit()
    return {"ok": True, "id": dep_id}
