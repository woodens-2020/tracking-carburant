"""
Tables / Commandes : la vente d'une table encaissée va au bar de la session
du caissier qui encaisse, et entre dans son rapport de session.

Régression : la commande était créée sans caissier et l'encaissement
n'envoyait ni caissier ni bar — toute vente de table partait au Bar Devant,
hors session, même pour une caissière du Bar Piscine.

Lancer seul : cd backend && python -m pytest tests/test_commande_bar.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TMP = tempfile.mkdtemp(prefix="konekta-commande-")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(_TMP, "tests.db").replace("\\", "/")
os.environ["ADMIN_API_KEY"] = "test-commande-key"
os.environ["OTP_ENABLED"] = "false"
os.environ["SECURE_COOKIES"] = "false"

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

H = {"X-API-Key": "test-commande-key"}


@pytest.fixture(scope="module")
def client():
    import main
    with TestClient(main.app) as c:
        yield c


@pytest.fixture()
def db(client):
    from database import SessionLocal
    from models import Utilisateur
    s = SessionLocal()
    if not s.query(Utilisateur).filter_by(username="admin").first():
        s.add(Utilisateur(username="admin", password_hash="x", nom_complet="Admin", role="admin", actif=True))
        s.commit()
    try:
        yield s
    finally:
        s.close()


_n = [0]


def _num():
    _n[0] += 1
    return _n[0]


def _employe(db):
    from models import Employe
    from tz_utils import today_haiti
    e = Employe(nom="Caisse", prenom=f"T{_num()}", poste="Caissière",
                date_embauche=today_haiti(), salaire_base=Decimal("0"), actif=True)
    db.add(e)
    db.commit()
    return e


def _produit(client, lieu=None):
    r = client.post("/api/pos/produits", headers=H, json={
        "nom": f"Boisson {_num()}", "categorie": "boisson", "prix_initial": 100, "lieu": lieu})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _stock(client, pid, lieu, qte=50):
    r = client.post(f"/api/pos/produits/{pid}/approvisionnement", headers=H,
                    json={"nb_unites_vrac": qte, "lieu": lieu})
    assert r.status_code == 201, r.text


def _table(client, pid, caissier_id=None):
    body = {"numero_table": f"T{_num()}", "lignes": []}
    if caissier_id:
        body["caissier_id"] = caissier_id
    r = client.post("/api/pos/commandes", headers=H, json=body)
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    r = client.post(f"/api/pos/commandes/{cid}/lignes", headers=H, json={"produit_id": pid, "quantite": 2})
    assert r.status_code == 201, r.text
    return cid


def _ouvrir(client, emp, lieu):
    r = client.post("/api/pos/caisse/sessions/ouvrir", headers=H, json={"caissier_id": emp.id, "lieu": lieu})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_table_encaissee_par_caissiere_piscine_va_au_bar_piscine(client, db):
    """Table ouverte sans caissier, encaissée par une caissière en session
    Bar Piscine : vente au Bar Piscine, dans sa session."""
    from models import BarVente
    emp = _employe(db)
    pid = _produit(client)
    _stock(client, pid, "PISCINE")
    sid = _ouvrir(client, emp, "PISCINE")
    cid = _table(client, pid)
    r = client.put(f"/api/pos/commandes/{cid}/encaisser", headers=H,
                   json={"mode_paiement": "CASH", "caissier_id": emp.id, "lieu": "PISCINE"})
    assert r.status_code == 200, r.text
    v = db.get(BarVente, r.json()["vente_id"])
    assert v.lieu == "PISCINE"
    assert v.session_id == sid
    assert v.caissier_id == emp.id


def test_session_fait_foi_sur_le_bar_envoye(client, db):
    """La session du caissier décide, même si l'écran envoie l'autre bar."""
    from models import BarVente
    emp = _employe(db)
    pid = _produit(client)
    _stock(client, pid, "PISCINE")
    sid = _ouvrir(client, emp, "PISCINE")
    cid = _table(client, pid)
    r = client.put(f"/api/pos/commandes/{cid}/encaisser", headers=H,
                   json={"mode_paiement": "CASH", "caissier_id": emp.id, "lieu": "DEVANT"})
    assert r.status_code == 200, r.text
    v = db.get(BarVente, r.json()["vente_id"])
    assert v.lieu == "PISCINE" and v.session_id == sid


def test_caissier_de_la_table_utilise_si_l_encaisseur_n_en_a_pas(client, db):
    """Table ouverte par une caissière (caissier_id à la création) puis
    encaissée sans caissier : la vente suit la session de la table."""
    from models import BarVente
    emp = _employe(db)
    pid = _produit(client)
    _stock(client, pid, "PISCINE")
    sid = _ouvrir(client, emp, "PISCINE")
    cid = _table(client, pid, caissier_id=emp.id)
    r = client.put(f"/api/pos/commandes/{cid}/encaisser", headers=H, json={"mode_paiement": "CASH"})
    assert r.status_code == 200, r.text
    v = db.get(BarVente, r.json()["vente_id"])
    assert v.lieu == "PISCINE" and v.session_id == sid


def test_sans_session_le_bar_choisi_est_respecte(client, db):
    """Admin sans session : le bar choisi à l'encaissement est gardé."""
    from models import BarVente
    pid = _produit(client)
    _stock(client, pid, "PISCINE")
    cid = _table(client, pid)
    r = client.put(f"/api/pos/commandes/{cid}/encaisser", headers=H,
                   json={"mode_paiement": "CASH", "lieu": "PISCINE"})
    assert r.status_code == 200, r.text
    v = db.get(BarVente, r.json()["vente_id"])
    assert v.lieu == "PISCINE" and v.session_id is None


def test_bar_de_l_ecran_si_rien_n_est_envoye(client, db):
    """Appel depuis une page Bar Piscine (?lieu=PISCINE) sans bar dans le corps."""
    from models import BarVente
    pid = _produit(client)
    _stock(client, pid, "PISCINE")
    cid = _table(client, pid)
    r = client.put(f"/api/pos/commandes/{cid}/encaisser?lieu=PISCINE", headers=H, json={"mode_paiement": "CASH"})
    assert r.status_code == 200, r.text
    assert db.get(BarVente, r.json()["vente_id"]).lieu == "PISCINE"


def test_ancien_comportement_sans_rien_reste_bar_devant(client, db):
    from models import BarVente
    pid = _produit(client)
    _stock(client, pid, "DEVANT")
    cid = _table(client, pid)
    r = client.put(f"/api/pos/commandes/{cid}/encaisser", headers=H, json={"mode_paiement": "CASH"})
    assert r.status_code == 200, r.text
    assert db.get(BarVente, r.json()["vente_id"]).lieu == "DEVANT"


def test_vente_de_table_comptee_dans_le_rapport_de_session(client, db):
    """La vente de table apparaît dans le total de la session de la caissière."""
    emp = _employe(db)
    pid = _produit(client)
    _stock(client, pid, "PISCINE")
    _ouvrir(client, emp, "PISCINE")
    avant = client.get(f"/api/pos/caisse/dashboard?caissier_id={emp.id}", headers=H).json()
    cid = _table(client, pid)
    r = client.put(f"/api/pos/commandes/{cid}/encaisser", headers=H,
                   json={"mode_paiement": "CASH", "caissier_id": emp.id, "lieu": "PISCINE"})
    assert r.status_code == 200, r.text
    apres = client.get(f"/api/pos/caisse/dashboard?caissier_id={emp.id}", headers=H).json()
    assert apres["nb_ventes"] == avant["nb_ventes"] + 1, (avant, apres)
