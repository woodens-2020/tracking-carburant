"""
Division Bar Devant / Bar Piscine : l'employé connecté au Bar Devant
travaille pour le Bar Devant, connecté au Bar Piscine pour le Bar Piscine.
Le bar choisi à l'ouverture de sa session fait foi pour ses ventes, ses
commandes et toutes ses pages — quel que soit l'écran du menu utilisé.

Lancer seul : cd backend && python -m pytest tests/test_division_bars.py
"""
import os
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_TMP = tempfile.mkdtemp(prefix="konekta-division-")
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(_TMP, "tests.db").replace("\\", "/")
os.environ["ADMIN_API_KEY"] = "test-division-key"
os.environ["OTP_ENABLED"] = "false"
os.environ["SECURE_COOKIES"] = "false"

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

H = {"X-API-Key": "test-division-key"}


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


def _employe(db, poste="Caissière"):
    """Employé lié à un compte utilisateur de même poste."""
    from models import Employe, Utilisateur
    from tz_utils import today_haiti
    k = _num()
    u = Utilisateur(username=f"div{k}", password_hash="x", nom_complet=f"Div {k}",
                    role="operateur", poste=poste, actif=True)
    db.add(u)
    db.commit()
    e = Employe(nom="Div", prenom=str(k), poste=poste, date_embauche=today_haiti(),
                salaire_base=Decimal("0"), actif=True, utilisateur_id=u.id)
    db.add(e)
    db.commit()
    return e, u


def _produit(client):
    r = client.post("/api/pos/produits", headers=H, json={
        "nom": f"Article div {_num()}", "categorie": "boisson", "prix_initial": 100})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _stock(client, pid, lieu, qte=50):
    r = client.post(f"/api/pos/produits/{pid}/approvisionnement", headers=H,
                    json={"nb_unites_vrac": qte, "lieu": lieu})
    assert r.status_code == 201, r.text


def _ouvrir(client, emp, lieu):
    r = client.post("/api/pos/caisse/sessions/ouvrir", headers=H, json={"caissier_id": emp.id, "lieu": lieu})
    assert r.status_code == 200, r.text
    assert r.json()["lieu"] == lieu


def _req(user):
    return SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(id=user.id)))


# ── Le bar de la session de la caissière ──────────────────────────

@pytest.mark.parametrize("lieu", ["DEVANT", "PISCINE"])
def test_caissiere_suit_le_bar_de_sa_session(client, db, lieu):
    from pos_service import lieu_bar_caissiere
    emp, u = _employe(db)
    assert lieu_bar_caissiere(u.id, db) is None          # pas encore de session
    _ouvrir(client, emp, lieu)
    assert lieu_bar_caissiere(u.id, db) == lieu


def test_manager_garde_les_deux_bars(client, db):
    from pos_service import lieu_bar_caissiere
    emp, u = _employe(db, poste="Manager")
    _ouvrir(client, emp, "PISCINE")
    assert lieu_bar_caissiere(u.id, db) is None


def test_ecran_de_l_autre_bar_remplace_par_le_bar_de_la_session(client, db):
    """Caissière connectée au Bar Piscine qui ouvre une page du Bar Devant :
    ses listes/rapports restent ceux du Bar Piscine."""
    from pos_routes import _dept
    emp, u = _employe(db)
    _ouvrir(client, emp, "PISCINE")
    assert _dept(_req(u), "DEVANT", db) == "PISCINE"
    assert _dept(_req(u), "PISCINE", db) == "PISCINE"


def test_ecran_sans_session_inchange(client, db):
    from pos_routes import _dept
    emp, u = _employe(db)
    assert _dept(_req(u), "DEVANT", db) == "DEVANT"
    assert _dept(_req(u), "PISCINE", db) == "PISCINE"
    assert _dept(_req(u), None, db) is None


def test_session_soumise_libere_le_bar(client, db):
    from models import BarSessionCaisse
    from pos_service import lieu_bar_caissiere
    emp, u = _employe(db)
    _ouvrir(client, emp, "PISCINE")
    s = db.query(BarSessionCaisse).filter_by(caissier_id=emp.id).one()
    s.statut = "SOUMIS"
    db.commit()
    assert lieu_bar_caissiere(u.id, db) is None


# ── Ventes ────────────────────────────────────────────────────────

@pytest.mark.parametrize("bar,ecran", [("DEVANT", "PISCINE"), ("PISCINE", "DEVANT"),
                                       ("DEVANT", "DEVANT"), ("PISCINE", "PISCINE")])
def test_ventes_vont_au_bar_de_connexion(client, db, bar, ecran):
    from models import BarVente
    emp, _ = _employe(db)
    pid = _produit(client)
    _stock(client, pid, bar)
    _ouvrir(client, emp, bar)
    r = client.post(f"/api/pos/ventes?lieu={ecran}", headers=H, json={
        "caissier_id": emp.id, "lignes": [{"produit_id": pid, "quantite": 1}]})
    assert r.status_code == 201, r.text
    assert db.get(BarVente, r.json()["vente_id"]).lieu == bar
    # …et apparaît dans les rapports de CE bar seulement.
    autre = "PISCINE" if bar == "DEVANT" else "DEVANT"
    ids_bar = {v["id"] for v in client.get(f"/api/pos/ventes?limit=500&lieu={bar}", headers=H).json()}
    ids_autre = {v["id"] for v in client.get(f"/api/pos/ventes?limit=500&lieu={autre}", headers=H).json()}
    assert r.json()["vente_id"] in ids_bar
    assert r.json()["vente_id"] not in ids_autre


def test_session_piscine_dans_les_sessions_piscine(client, db):
    emp, _ = _employe(db)
    _ouvrir(client, emp, "PISCINE")
    ids_p = {s["caissier_id"] for s in client.get("/api/pos/caisse/sessions?lieu=PISCINE", headers=H).json()}
    ids_d = {s["caissier_id"] for s in client.get("/api/pos/caisse/sessions?lieu=DEVANT", headers=H).json()}
    assert emp.id in ids_p and emp.id not in ids_d


# ── Commandes ─────────────────────────────────────────────────────

def test_commande_sans_caissier_encaissee_au_bar_piscine(client, db):
    from models import BarVente
    pid = _produit(client)
    _stock(client, pid, "PISCINE")
    r = client.post("/api/pos/commandes?lieu=PISCINE", headers=H, json={
        "client": "Table 3", "lignes": [{"produit_id": pid, "quantite": 1}]})
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    r = client.put(f"/api/pos/commandes/{cid}/encaisser?lieu=PISCINE", headers=H, json={"mode_paiement": "CASH"})
    assert r.status_code == 200, r.text
    assert db.get(BarVente, r.json()["vente_id"]).lieu == "PISCINE"


def test_commande_de_caissiere_suit_sa_session(client, db):
    from models import BarVente
    emp, _ = _employe(db)
    pid = _produit(client)
    _stock(client, pid, "PISCINE")
    _ouvrir(client, emp, "PISCINE")
    r = client.post("/api/pos/commandes", headers=H, json={
        "caissier_id": emp.id, "lignes": [{"produit_id": pid, "quantite": 1}]})
    assert r.status_code == 201, r.text
    r = client.put(f"/api/pos/commandes/{r.json()['id']}/encaisser?lieu=DEVANT", headers=H,
                   json={"mode_paiement": "CASH"})
    assert r.status_code == 200, r.text
    assert db.get(BarVente, r.json()["vente_id"]).lieu == "PISCINE"


# ── Rapport général (Caisse) : l'exemple de la direction ──────────

@pytest.mark.parametrize("bar,ecran", [("DEVANT", "PISCINE"), ("PISCINE", "DEVANT"), ("DEVANT", "DEVANT")])
def test_rapport_general_3_coca(client, db, bar, ecran):
    """« Je me connecte au Bar Devant, je vends 3 Coca : dans le rapport
    général ils sont au Bar Devant, jamais au Bar Piscine. »"""
    from datetime import date, timedelta
    emp, _ = _employe(db)
    pid = _produit(client)
    _stock(client, pid, bar)
    per = f"date_debut={date.today() - timedelta(days=1)}&date_fin={date.today() + timedelta(days=1)}"
    avant = client.get(f"/api/caisse/rapport?{per}", headers=H).json()["autres_departements"]["bars"]
    _ouvrir(client, emp, bar)
    r = client.post(f"/api/pos/ventes?lieu={ecran}", headers=H, json={
        "caissier_id": emp.id, "lignes": [{"produit_id": pid, "quantite": 3}], "mode_paiement": "CASH"})
    assert r.status_code == 201, r.text
    apres = client.get(f"/api/caisse/rapport?{per}", headers=H).json()["autres_departements"]["bars"]
    autre = "PISCINE" if bar == "DEVANT" else "DEVANT"
    assert round(apres[bar]["entrees"] - avant[bar]["entrees"], 2) == 300.0
    assert apres[autre]["entrees"] == avant[autre]["entrees"]


def test_session_d_hier_non_soumise_n_impose_pas_son_bar(client, db):
    """Session Piscine d'hier jamais soumise : aujourd'hui elle n'impose plus
    le Bar Piscine aux pages de l'employé (il doit la soumettre)."""
    from datetime import datetime, timedelta, timezone
    from models import BarSessionCaisse
    from pos_service import lieu_bar_caissiere
    from pos_routes import _dept
    emp, u = _employe(db)
    _ouvrir(client, emp, "PISCINE")
    s = db.query(BarSessionCaisse).filter_by(caissier_id=emp.id).one()
    s.created_at = datetime.now(timezone.utc) - timedelta(hours=20)
    db.commit()
    assert lieu_bar_caissiere(u.id, db) is None
    assert _dept(_req(u), "DEVANT", db) == "DEVANT"
    d = client.get(f"/api/pos/caisse/dashboard?caissier_id={emp.id}", headers=H).json()
    assert d["session_ouverte_le"] and d["lieu"] == "PISCINE"


def test_service_de_nuit_garde_son_bar(client, db):
    from datetime import datetime, timedelta, timezone
    from models import BarSessionCaisse
    from pos_service import lieu_bar_caissiere
    emp, u = _employe(db)
    _ouvrir(client, emp, "PISCINE")
    s = db.query(BarSessionCaisse).filter_by(caissier_id=emp.id).one()
    s.created_at = datetime.now(timezone.utc) - timedelta(hours=5)   # 22 h → 3 h
    db.commit()
    assert lieu_bar_caissiere(u.id, db) == "PISCINE"
