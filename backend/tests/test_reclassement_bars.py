"""
Reclassement des ventes passées dans le bar où l'employé était connecté.

Lancer seul : cd backend && python -m pytest tests/test_reclassement_bars.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TMP = tempfile.mkdtemp(prefix="konekta-reclass-")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(_TMP, "tests.db").replace("\\", "/")
os.environ["ADMIN_API_KEY"] = "test-reclass-key"
os.environ["OTP_ENABLED"] = "false"
os.environ["SECURE_COOKIES"] = "false"

from datetime import timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client():
    import main
    with TestClient(main.app) as c:
        yield c


@pytest.fixture()
def db(client):
    from database import SessionLocal
    from models import AuditLog
    s = SessionLocal()
    s.query(AuditLog).filter(AuditLog.action == "reclassement_bars_v1").delete()
    s.commit()
    from models import BarProduit
    if s.query(BarProduit).first() is None:
        r = client.post("/api/pos/produits", headers={"X-API-Key": "test-reclass-key"},
                        json={"nom": "Prod RC", "categorie": "boisson", "prix_initial": 100})
        assert r.status_code == 201, r.text
    try:
        yield s
    finally:
        s.close()


_n = [0]


def _num():
    _n[0] += 1
    return _n[0]


def _employe(db):
    from models import Employe, Utilisateur
    from tz_utils import today_haiti
    k = _num()
    u = Utilisateur(username=f"rc{k}", password_hash="x", nom_complet=f"RC {k}", role="operateur",
                    poste="Caissière", actif=True)
    db.add(u)
    db.commit()
    e = Employe(nom="RC", prenom=str(k), poste="Caissière", date_embauche=today_haiti(),
                salaire_base=Decimal("0"), actif=True, utilisateur_id=u.id)
    db.add(e)
    db.commit()
    return e, u


def _maintenant():
    from tz_utils import now_haiti
    return now_haiti().astimezone(timezone.utc)


def _session(db, emp, lieu, debut, statut="SOUMIS", soumis=None):
    from models import BarSessionCaisse
    from tz_utils import HAITI_TZ
    s = BarSessionCaisse(caissier_id=emp.id, date_session=debut.astimezone(HAITI_TZ).date(),
                         numero_session=1, statut=statut, lieu=lieu, created_at=debut,
                         soumis_at=soumis)
    db.add(s)
    db.commit()
    return s


def _vente(db, quand, lieu=None, caissier=None, session=None, utilisateur=None):
    from models import BarVente, BarMouvementStock, BarProduit
    p = db.query(BarProduit).first()
    v = BarVente(numero_ticket=f"RC{_num():06d}", caissier_id=caissier.id if caissier else None,
                 session_id=session.id if session else None, date_heure=quand, lieu=lieu,
                 montant_total=Decimal("100"), mode_paiement="CASH", statut="PAYEE",
                 montant_paye=Decimal("100"), montant_restant=Decimal("0"))
    db.add(v)
    db.commit()
    if utilisateur:
        db.add(BarMouvementStock(produit_id=p.id, type_mouvement="SORTIE_VENTE", quantite=Decimal("-1"),
                                 reference_vente_id=v.id, utilisateur_id=utilisateur.id,
                                 date_mouvement=quand, lieu=lieu))
        db.commit()
    return v


def test_table_sans_caissier_va_au_bar_de_la_session(db):
    """Table encaissée sans caissier au Bar Devant par une employée connectée
    au Bar Piscine → Bar Piscine, et dans son rapport de session."""
    from reclassement_bars import appliquer
    emp, u = _employe(db)
    debut = _maintenant() - timedelta(hours=5)
    s = _session(db, emp, "PISCINE", debut, soumis=debut + timedelta(hours=3))
    v = _vente(db, debut + timedelta(hours=1), lieu="DEVANT", utilisateur=u)
    r = appliquer(db)
    db.refresh(v)
    assert (v.lieu, v.session_id, v.caissier_id) == ("PISCINE", s.id, emp.id)
    assert r["par_sens"].get("DEVANT -> PISCINE", 0) >= 1


def test_vente_de_session_avec_mauvais_bar(db):
    from reclassement_bars import appliquer
    emp, _ = _employe(db)
    debut = _maintenant() - timedelta(hours=5)
    s = _session(db, emp, "DEVANT", debut)
    v = _vente(db, debut + timedelta(hours=1), lieu="PISCINE", caissier=emp, session=s)
    appliquer(db)
    db.refresh(v)
    assert v.lieu == "DEVANT" and v.session_id == s.id


def test_vente_sans_session_du_caissier_rattachee_par_l_heure(db):
    from reclassement_bars import appliquer
    emp, _ = _employe(db)
    debut = _maintenant() - timedelta(hours=5)
    s = _session(db, emp, "PISCINE", debut, soumis=debut + timedelta(hours=2))
    dedans = _vente(db, debut + timedelta(hours=1), lieu="DEVANT", caissier=emp)
    apres = _vente(db, debut + timedelta(days=2), lieu="DEVANT", caissier=emp)   # 2 jours après
    appliquer(db)
    db.refresh(dedans)
    db.refresh(apres)
    assert dedans.lieu == "PISCINE" and dedans.session_id == s.id
    assert apres.lieu == "DEVANT" and apres.session_id is None      # hors session : inchangée


def test_sans_indice_inchangee_et_bonne_vente_intacte(db):
    from reclassement_bars import appliquer
    emp, _ = _employe(db)
    debut = _maintenant() - timedelta(hours=5)
    s = _session(db, emp, "DEVANT", debut)
    bonne = _vente(db, debut + timedelta(hours=1), lieu="DEVANT", caissier=emp, session=s)
    orpheline = _vente(db, debut + timedelta(hours=1), lieu="DEVANT")
    appliquer(db)
    db.refresh(bonne)
    db.refresh(orpheline)
    assert (bonne.lieu, bonne.session_id) == ("DEVANT", s.id)
    assert (orpheline.lieu, orpheline.session_id, orpheline.caissier_id) == ("DEVANT", None, None)


def test_une_seule_fois_et_annulable(db):
    from reclassement_bars import appliquer, annuler_reclassement
    emp, u = _employe(db)
    debut = _maintenant() - timedelta(hours=5)
    _session(db, emp, "PISCINE", debut, soumis=debut + timedelta(hours=3))
    v = _vente(db, debut + timedelta(hours=1), lieu="DEVANT", utilisateur=u)
    assert appliquer(db) is not None
    assert appliquer(db) is None                  # marqueur : jamais rejoué
    db.refresh(v)
    assert v.lieu == "PISCINE"
    assert annuler_reclassement(db) >= 1
    db.refresh(v)
    assert (v.lieu, v.session_id, v.caissier_id) == ("DEVANT", None, None)


def test_rapport_de_session_compte_la_vente_reclassee(client, db):
    from reclassement_bars import appliquer
    emp, u = _employe(db)
    debut = _maintenant() - timedelta(hours=5)
    s = _session(db, emp, "PISCINE", debut, soumis=debut + timedelta(hours=3))
    _vente(db, debut + timedelta(hours=1), lieu="DEVANT", utilisateur=u)
    H = {"X-API-Key": "test-reclass-key"}
    avant = client.get(f"/api/pos/caisse/sessions/{s.id}", headers=H).json()["nb_ventes"]
    appliquer(db)
    apres = client.get(f"/api/pos/caisse/sessions/{s.id}", headers=H).json()["nb_ventes"]
    assert apres == avant + 1
