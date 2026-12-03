from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def make_user(email="asha@example.com"):
    return client.post("/v1/users", json={"name": "Asha", "email": email})


def make_obligation(uid, **over):
    body = {"user_id": uid, "kind": "SALARY", "category": "cook",
            "payee_name": "Meena", "amount_paise": 800000, "due_day": 5}
    body.update(over)
    return client.post("/v1/obligations", json=body)


def test_user_and_obligation_crud():
    r = make_user()
    assert r.status_code == 201
    uid = r.json()["id"]
    assert make_user().status_code == 409  # duplicate email

    r = make_obligation(uid)
    assert r.status_code == 201
    oid = r.json()["id"]
    assert make_obligation(uid).status_code == 409  # duplicate payee+category

    r = client.get("/v1/obligations", params={"user_id": uid})
    assert r.json()["count"] == 1

    r = client.patch(f"/v1/obligations/{oid}", json={"amount_paise": 900000})
    assert r.status_code == 200
    assert client.patch(f"/v1/obligations/{oid}", json={"amount_paise": -1}).status_code == 422

    assert client.post(f"/v1/obligations/{oid}/pause").json()["active"] is False
    assert client.delete(f"/v1/obligations/{oid}").json()["deleted"] is True


def test_validation_errors():
    uid = make_user("v@example.com").json()["id"]
    assert make_obligation(uid, amount_paise=0).status_code == 422
    assert make_obligation(uid, due_day=32).status_code == 422
    assert make_obligation(uid, kind="BILL", category="cook").status_code == 422
    assert make_obligation(999999).status_code == 404
    bad = client.post("/v1/users", json={"name": "X", "email": "not-an-email"})
    assert bad.status_code == 422


def test_materialize_mark_paid_flow():
    uid = make_user("flow@example.com").json()["id"]
    make_obligation(uid, payee_name="Ravi", category="driver", kind="SALARY")
    assert client.post("/v1/scheduler/materialise").status_code == 200
    occ = client.get("/v1/occurrences", params={"user_id": uid}).json()["items"]
    assert occ, "expected at least one materialised occurrence"
    oid = occ[0]["id"]
    assert client.post(f"/v1/occurrences/{oid}/mark-paid").json()["status"] == "PAID"
    # Idempotent second tap, and its queued reminders are cancelled.
    assert client.post(f"/v1/occurrences/{oid}/mark-paid").json()["already_paid"] is True
    jobs = client.get("/v1/reminder-jobs", params={"status": "CANCELLED"}).json()["items"]
    assert any(j["occurrence_id"] == oid for j in jobs)
    assert client.post(f"/v1/occurrences/{oid}/skip").status_code == 409


def test_upcoming_and_snooze():
    uid = make_user("snooze@example.com").json()["id"]
    make_obligation(uid, payee_name="Kamala", category="cleaner")
    client.post("/v1/scheduler/materialise")
    up = client.get(f"/v1/users/{uid}/upcoming", params={"days": 31}).json()["items"]
    assert up and up[0]["payee_name"] == "Kamala"
    oid = up[0]["id"]
    before = client.get("/v1/reminder-jobs").json()["items"]
    mine = [j for j in before if j["occurrence_id"] == oid and j["status"] == "QUEUED"]
    r = client.post(f"/v1/occurrences/{oid}/snooze", json={"days": 2})
    assert r.status_code == 200 and r.json()["jobs_moved"] == len(mine)
    assert client.post(f"/v1/occurrences/{oid}/snooze", json={"days": 9}).status_code == 422
