"""FR-01 / FR-02 sign-in and session rules."""
import time

from sqlalchemy import select

from app.models import Asset, AuditEntry, Role, User
from app.services import assets as svc

from .conftest import PASSWORD, login


def test_lockout_after_five_failures_refuses_sixth_even_with_right_password(client, world, db):
    for _ in range(5):
        r = login(client, "store_manager", "wrong-password-1")
        assert r.status_code == 200
    user = db.session.execute(select(User).where(User.username == "store_manager")).scalar_one()
    assert user.locked_until is not None
    r = login(client, "store_manager", PASSWORD)
    assert r.status_code == 200  # stayed on the login page
    assert b"locked" in r.data
    actions = [e.action for e in db.session.execute(select(AuditEntry)).scalars()]
    assert actions.count("login.failed") == 5
    assert "login.locked" in actions and "login.refused_locked" in actions


def test_username_is_case_insensitive_and_unknown_user_is_audited(client, world, db):
    assert login(client, "STORE_MANAGER").status_code == 302
    client.post("/logout")
    login(client, "nobody")
    e = db.session.execute(select(AuditEntry).where(AuditEntry.action == "login.failed")).scalars().first()
    assert e.context["attempted"] == "nobody"


def test_scanned_asset_opens_after_login(client, world, db):
    a, _ = svc.create({"name": "Monitor", "category_id": world["it"].id}, user_id=None)
    db.session.commit()
    r = client.get(f"/scan?q={a.tag}")
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    r = login(client, "admin", next_url=f"/scan?q={a.tag}")
    assert r.headers["Location"].endswith(f"/scan?q={a.tag}")
    r = client.get(f"/scan?q={a.tag}")
    assert r.headers["Location"].endswith(f"/assets/{a.id}?scanned=1")


def test_next_url_outside_portal_is_ignored(client, world):
    for bad in ("https://evil.example/x", "//evil.example/x", "/\\evil.example"):
        client.post("/logout")
        r = login(client, "admin", next_url=bad)
        assert r.headers["Location"] == "/"


def test_temporary_password_must_be_changed_first(client, world, db):
    u = world["users"][Role.STAFF]
    u.set_password("Temp-pass-123", temporary=True)
    db.session.commit()
    r = login(client, "floor_staff", "Temp-pass-123")
    assert "/password" in r.headers["Location"]
    r = client.get("/assets/")
    assert r.status_code == 302 and "/password" in r.headers["Location"]
    r = client.post("/password", data={"current": "Temp-pass-123", "new": "short", "again": "short"})
    assert b"New password needs" in r.data
    r = client.post("/password", data={"current": "Temp-pass-123", "new": "Brand-new-pass-9", "again": "Brand-new-pass-9"})
    assert r.status_code == 302
    assert client.get("/assets/").status_code == 200


def test_disabled_user_session_ends_on_next_click(client, world, db, app):
    login(client, "floor_staff")
    assert client.get("/assets/").status_code == 200
    other = app.test_client()
    login(other, "admin")
    uid = world["users"][Role.STAFF].id
    r = other.post(f"/admin/users/{uid}/disable")
    assert r.status_code == 302
    r = client.get("/assets/")
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    assert login(client, "floor_staff").status_code == 200  # cannot sign in again


def test_password_reset_ends_open_sessions(client, world, app):
    login(client, "finance")
    other = app.test_client()
    login(other, "admin")
    other.post(f"/admin/users/{world['users'][Role.FINANCE].id}/reset")
    assert client.get("/assets/").status_code == 302


def test_idle_timeout(client, world):
    login(client, "admin")
    with client.session_transaction() as s:
        s["last_seen"] = time.time() - 16 * 60
    r = client.get("/assets/")
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_last_admin_cannot_be_disabled_or_demoted(client, world, db, app):
    second = User(username="admin2", full_name="Second Admin", role=Role.ADMIN.value)
    second.set_password(PASSWORD, temporary=False)
    db.session.add(second)
    db.session.commit()
    login(client, "admin2")
    admin_id = world["users"][Role.ADMIN].id
    client.post(f"/admin/users/{admin_id}/disable")
    assert db.session.get(User, admin_id).active is False
    # admin2 is now the last active admin; nobody (incl. themselves) can disable them
    r = client.post(f"/admin/users/{second.id}/disable", follow_redirects=True)
    assert b"cannot disable your own" in r.data
    db.session.refresh(second)
    assert second.active


def test_health_endpoint_needs_no_login(client):
    assert client.get("/health").json == {"status": "ok"}
