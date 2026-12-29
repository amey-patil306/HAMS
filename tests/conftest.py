"""Test fixtures. Runs on in-memory SQLite by default; set TEST_DATABASE_URL to a
scratch PostgreSQL database to run the same suite against PostgreSQL."""
from __future__ import annotations

import os

import pytest
from flask import g

os.environ.setdefault("HAMS_ENV", "testing")

from app import create_app  # noqa: E402
from app.extensions import db as _db  # noqa: E402
from app.models import AssetClass, Category, Department, Location, Role, User  # noqa: E402

PASSWORD = "Correct-horse-42"


@pytest.fixture()
def app():
    app = create_app("testing")

    def _fresh_user():
        # The fixture keeps one app context open, so `g` would carry the signed-in user
        # from one test client to the next. Real requests each get their own context.
        g.pop("_login_user", None)
    app.before_request_funcs.setdefault(None, []).insert(0, _fresh_user)
    with app.app_context():
        _db.drop_all()
        _db.create_all()
        yield app
        _db.session.remove()
        _db.drop_all()


@pytest.fixture()
def db(app):
    return _db


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def world(db):
    """A small hospital: two departments, a store, a ward, categories, and one user per role."""
    icu = Department(name="ICU")
    it_dept = Department(name="IT Department")
    store = Location(building="Main Store", is_store=True)
    it_store = Location(building="IT Store", is_store=True, department=it_dept)
    ward = Location(building="Main Building", floor="2", ward="ICU", department=icu)
    med = Category(name="Medical equipment", code="MED", asset_class=AssetClass.MEDICAL.value, useful_life_years=13,
                   required_fields=["serial_no"])
    it = Category(name="IT", code="IT", asset_class=AssetClass.IT.value, useful_life_years=3)
    db.session.add_all([icu, it_dept, store, it_store, ward, med, it])
    db.session.flush()
    desktop = Category(name="Desktop", code="DESKTOP", parent_id=it.id, asset_class="it")
    db.session.add(desktop)
    users = {}
    for role in Role:
        u = User(username=role.value, full_name=f"{role.label} Person", role=role.value)
        u.set_password(PASSWORD, temporary=False)
        if role in (Role.INCHARGE, Role.STAFF):
            u.departments = [icu]
        db.session.add(u)
        users[role] = u
    db.session.commit()
    return {"icu": icu, "it_dept": it_dept, "store": store, "it_store": it_store, "ward": ward, "med": med,
            "it": it, "desktop": desktop, "users": users}


def login(client, username, password=PASSWORD, next_url=None):
    data = {"username": username, "password": password}
    if next_url:
        data["next"] = next_url
    return client.post("/login", data=data)


@pytest.fixture()
def as_role(client, world):
    """as_role(Role.STORE) -> client signed in as that role."""
    def _as(role):
        client.post("/logout")
        r = login(client, role.value)
        assert r.status_code == 302, r.data
        return client
    return _as
