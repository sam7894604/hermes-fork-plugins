"""Dashboard members-only endpoints, run against the REAL WhitelistStore (in-memory config)."""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.fork_plugins._plugin_loader import load_fork_plugin

# Bound once at import: other tests swap ``sys.modules[...whitelist_store]`` for fakes.
_real_store_module = sys.modules[load_fork_plugin("platforms/line").adapter.WhitelistStore.__module__]
RealStore = _real_store_module.WhitelistStore
RealError = _real_store_module.WhitelistError


@pytest.fixture
def cfg(monkeypatch):
    data = {"platforms": {"line": {"whitelist": {"groups": ["Cg"]}, "admins": ["Uboss"]}}}

    def writer(key, value):
        data["platforms"]["line"][key] = value

    mod = types.ModuleType("hermes_plugins.platforms__line.whitelist_store")
    mod.WhitelistStore = lambda *a, **k: RealStore(loader=lambda: data, writer=writer)
    mod.WhitelistError = RealError
    # The dashboard resolves the store from the first loaded ``...platforms__line...whitelist_store``.
    for name in [n for n in sys.modules if n.startswith("hermes_plugins.platforms__line") and n.endswith(".whitelist_store")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "hermes_plugins.platforms__line.whitelist_store", mod)
    return data


@pytest.fixture
def client(cfg):
    plugin_file = Path(__file__).resolve().parents[2] / "fork-plugins" / "line-whitelist" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_line_members_test", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/line-whitelist")
    return TestClient(app)


API = "/api/plugins/line-whitelist"


def test_group_rows_carry_mode(client):
    groups = client.get(f"{API}/authorized").json()["groups"]
    assert groups[0]["id"] == "Cg" and groups[0]["mode"] == "all" and groups[0]["member_count"] == 0


def test_add_members_switches_mode_and_lists_known(client, cfg):
    cfg["platforms"]["line"]["meta"] = {"groups": {"Cg": {"known_members": {
        "Ua": {"name": "Amy", "seen_at": 2}, "Ub": {"name": "Bob", "seen_at": 1}}}}}
    res = client.post(f"{API}/members/group/Cg", json={"user_ids": ["Ua"]})
    assert res.status_code == 200
    body = res.json()
    assert body["mode"] == "members"
    assert body["members"] == [{"id": "Ua", "name": "Amy"}]
    assert [(k["id"], k["is_member"]) for k in body["known"]] == [("Ua", True), ("Ub", False)]
    assert client.get(f"{API}/authorized").json()["groups"][0]["member_count"] == 1


def test_remove_member_keeps_members_mode(client):
    client.post(f"{API}/members/group/Cg", json={"user_ids": ["Ua"]})
    body = client.delete(f"{API}/members/group/Cg/Ua").json()
    assert body["mode"] == "members" and body["members"] == []


def test_mode_toggle(client):
    assert client.post(f"{API}/members/group/Cg/mode", json={"mode": "members"}).json()["mode"] == "members"
    assert client.post(f"{API}/members/group/Cg/mode", json={"mode": "all"}).json()["mode"] == "all"
    assert client.post(f"{API}/members/group/Cg/mode", json={"mode": "x"}).status_code == 400


def test_validation(client):
    assert client.post(f"{API}/members/user/Ua", json={"user_ids": ["Ub"]}).status_code == 400
    assert client.post(f"{API}/members/group/Cg", json={"user_ids": []}).status_code == 400
    assert client.post(f"{API}/members/group/Cg", json={"user_ids": ["Cnotauser"]}).status_code == 400
