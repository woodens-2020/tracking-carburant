"""
Reclassement des ventes passées : Bar Devant / Bar Piscine (demande de la
direction, 30/11/2026 — remplace la décision du 17/11 de laisser
l'historique tel quel).

Règle : une vente appartient au bar où l'employé qui l'a faite était
CONNECTÉ, c'est-à-dire au bar choisi à l'ouverture de sa session de caisse.

  1. Vente rattachée à une session (session_id) : bar de cette session.
  2. Vente sans session (ex. table encaissée sans caissier, vente faite
     avant le rattachement) : l'employé est le caissier de la vente, sinon
     l'utilisateur qui a enregistré sa sortie de stock ; si cet employé
     avait une session ouverte à l'heure de la vente, la vente rejoint
     cette session (son rapport) et son bar.
  3. Aucun indice (pas d'employé, pas de session à cette heure, session
     sans bar) : la vente reste telle quelle.

Seules les ventes changent (bar, session, caissier manquant). Les
mouvements de stock ne sont PAS déplacés : le stock de chaque bar a été
recompté et ajusté depuis ; les déplacer fausserait le stock actuel.

Une seule exécution (marqueur d'audit reclassement_bars_v1) ; chaque
changement y est journalisé (valeurs avant / après) pour pouvoir l'annuler
avec annuler_reclassement().
"""
from __future__ import annotations

import json
from collections import Counter

MARQUEUR = "reclassement_bars_v1"
_LIEUX = ("DEVANT", "PISCINE")


def _employe_de_la_vente(v, db):
    """Employé qui a fait la vente : son caissier, sinon l'utilisateur de sa
    sortie de stock (lié à une fiche employé)."""
    from models import BarMouvementStock, Employe
    if v.caissier_id:
        return v.caissier_id
    m = (db.query(BarMouvementStock.utilisateur_id)
         .filter(BarMouvementStock.reference_vente_id == v.id,
                 BarMouvementStock.type_mouvement == "SORTIE_VENTE",
                 BarMouvementStock.utilisateur_id.isnot(None))
         .order_by(BarMouvementStock.id).first())
    if not m:
        return None
    e = db.query(Employe.id).filter(Employe.utilisateur_id == m[0]).order_by(Employe.actif.desc(), Employe.id).first()
    return e[0] if e else None


def _comparable(dt, ref):
    """Aligne la présence de fuseau (SQLite stocke sans fuseau)."""
    if dt is None or ref is None:
        return dt
    if (dt.tzinfo is None) != (ref.tzinfo is None):
        return dt.replace(tzinfo=None) if dt.tzinfo else dt.replace(tzinfo=ref.tzinfo)
    return dt


def _session_a_l_heure(emp_id, quand, db):
    """Session de cet employé ouverte à l'heure `quand` (même fenêtre que
    les rapports de session : caisse_routes._fenetre_session)."""
    from models import BarSessionCaisse
    from caisse_routes import _fenetre_session
    candidates = (db.query(BarSessionCaisse)
                  .filter(BarSessionCaisse.caissier_id == emp_id)
                  .order_by(BarSessionCaisse.id.desc()).all())
    for s in candidates:
        if s.created_at is None:
            continue
        debut, fin = _fenetre_session(s, db)
        q = _comparable(quand, debut)
        if debut <= q < _comparable(fin, debut):
            return s
    return None


def calculer(db):
    """Liste des changements à faire (rien n'est écrit)."""
    from models import BarVente, BarSessionCaisse
    sessions = {s.id: s for s in db.query(BarSessionCaisse).all()}
    changements = []
    for v in db.query(BarVente).order_by(BarVente.id).all():
        cible_session = sessions.get(v.session_id) if v.session_id else None
        emp_id = v.caissier_id
        if cible_session is None:
            emp_id = _employe_de_la_vente(v, db)
            if emp_id:
                cible_session = _session_a_l_heure(emp_id, v.date_heure, db)
        if cible_session is None or cible_session.lieu not in _LIEUX:
            continue
        nouveau = {
            "lieu": cible_session.lieu,
            "session_id": cible_session.id,
            "caissier_id": v.caissier_id or cible_session.caissier_id,
        }
        avant = {"lieu": v.lieu, "session_id": v.session_id, "caissier_id": v.caissier_id}
        if nouveau != avant:
            changements.append({"vente_id": v.id, "ticket": v.numero_ticket,
                                "montant": float(v.montant_total or 0), "statut": v.statut,
                                "avant": avant, "apres": nouveau})
    return changements


def resume(changements):
    """Résumé lisible : combien de ventes vont de quel bar à quel bar."""
    sens = Counter(f"{c['avant']['lieu'] or 'SANS_BAR'} -> {c['apres']['lieu']}" for c in changements)
    montants = Counter()
    for c in changements:
        if c["statut"] != "ANNULEE":
            montants[f"{c['avant']['lieu'] or 'SANS_BAR'} -> {c['apres']['lieu']}"] += c["montant"]
    rattachees = sum(1 for c in changements if c["avant"]["session_id"] is None)
    return {
        "ventes_changees": len(changements),
        "par_sens": dict(sens),
        "montants_par_sens": {k: round(v, 2) for k, v in montants.items()},
        "rattachees_a_une_session": rattachees,
        "bar_change": sum(1 for c in changements if c["avant"]["lieu"] != c["apres"]["lieu"]),
    }


def appliquer(db):
    """Applique le reclassement une seule fois. Renvoie le résumé (ou None
    si déjà fait)."""
    from models import AuditLog, BarVente
    if db.query(AuditLog).filter(AuditLog.action == MARQUEUR).first():
        return None
    changements = calculer(db)
    for c in changements:
        v = db.get(BarVente, c["vente_id"])
        v.lieu = c["apres"]["lieu"]
        v.session_id = c["apres"]["session_id"]
        v.caissier_id = c["apres"]["caissier_id"]
    r = resume(changements)
    # Marqueur + journal complet dans la MÊME transaction que les changements.
    db.add(AuditLog(action=MARQUEUR, details=json.dumps({"resume": r, "changements": changements})))
    db.commit()
    return r


def annuler_reclassement(db):
    """Remet chaque vente reclassée dans son état d'avant (journal du
    marqueur) et retire le marqueur."""
    from models import AuditLog, BarVente
    log = db.query(AuditLog).filter(AuditLog.action == MARQUEUR).first()
    if not log:
        return 0
    n = 0
    for c in json.loads(log.details or "{}").get("changements", []):
        v = db.get(BarVente, c["vente_id"])
        if v is None:
            continue
        v.lieu = c["avant"]["lieu"]
        v.session_id = c["avant"]["session_id"]
        v.caissier_id = c["avant"]["caissier_id"]
        n += 1
    db.delete(log)
    db.commit()
    return n


def _apercu_detail(changements, db):
    """Par employé : combien de ses ventes changent de bar (journal)."""
    from models import Employe
    par_emp = Counter()
    for c in changements:
        eid = c["apres"]["caissier_id"]
        par_emp[(eid, f"{c['avant']['lieu'] or 'SANS_BAR'}->{c['apres']['lieu']}")] += 1
    noms = {e.id: f"{e.prenom} {e.nom}" for e in db.query(Employe).all()}
    return {f"{noms.get(eid, eid)} {sens}": n for (eid, sens), n in par_emp.most_common(40)}


def au_demarrage():
    """Appelé par database.init_db. Par défaut APERÇU seulement : le
    résumé de ce qui serait changé est écrit dans le journal, rien n'est
    modifié. RECLASSEMENT_BARS=appliquer applique une fois (marqueur)."""
    import os
    from database import SessionLocal
    db = SessionLocal()
    try:
        if os.getenv("RECLASSEMENT_BARS", "").strip().lower() != "appliquer":
            from models import AuditLog
            if db.query(AuditLog).filter(AuditLog.action == MARQUEUR).first():
                return
            ch = calculer(db)
            print(f"[reclassement bars] APERÇU (rien modifié) : {resume(ch)}", flush=True)
            print(f"[reclassement bars] APERÇU par employé : {_apercu_detail(ch, db)}", flush=True)
            return
        r = appliquer(db)
        if r is not None:
            print(f"[reclassement bars] fait : {r}", flush=True)
    except Exception as e:
        db.rollback()
        print(f"[reclassement bars] non fait : {e}", flush=True)
    finally:
        db.close()
