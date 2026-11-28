import os, secrets, tempfile
from pathlib import Path
from fastapi.testclient import TestClient
import server

# Generate a throwaway admin token (same format admin_ok reads from env)
ADMIN_TOKEN = secrets.token_hex(8)


def _make_client():
    """Return a TestClient that sees our throwaway admin token."""
    os.environ["ADMIN_TOKEN"] = ADMIN_TOKEN
    return TestClient(server.app)


# Ensure the archive DB is available: construct a temp archive with seed rows
def _temp_archive():
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        tmp_path = f.name
    from archive import Archive
    arch = Archive(path=tmp_path)
    arch.open()
    for set_no, name in [(958, "Mallard"), (321, "Lance Armstrong"), (524, "Josephine")]:
        arch.set_unit_meta(set_no, name, None)
    return arch, tmp_path


def test_admin_unit_no_token():
    """PUT without admin token returns 401."""
    arch, tmp_path = _temp_archive()
    try:
        client = _make_client()
        resp = client.put("/api/admin/unit/1", json={"name": "X"})
        assert resp.status_code == 401, f"Expected 401, got {resp.status_code}"
    finally:
        arch.close()


def test_admin_unit_with_token():
    """PUT with admin token stores a name; per-unit GET shows it."""
    arch, tmp_path = _temp_archive()
    try:
        # Monkeypatch archive.get to return our temp archive
        orig = server.archive.get
        server.archive.get = lambda: arch

        client = _make_client()
        # Seed a unit meta entry so GET returns something
        arch.set_unit_meta(1, "Original", None)
        got = arch.get_unit_meta(1)
        assert got["name"] == "Original"

        resp = client.put(
            "/api/admin/unit/1",
            json={"name": "Updated"},
            headers={"x-admin-token": ADMIN_TOKEN},
        )
        assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"
        data = resp.json()
        assert data["name"] == "Updated", f"Expected 'Updated', got {data}"

        # Per-unit GET shows the updated name
        got2 = arch.get_unit_meta(1)
        assert got2["name"] == "Updated", f"Expected 'Updated', got {got2}"
    finally:
        server.archive.get = orig
        arch.close()


def test_admin_unit_overlength_and_number():
    """PUT with name >60 chars returns 400; setting number 0 returns 400."""
    arch, tmp_path = _temp_archive()
    try:
        # Monkeypatch archive.get to return our temp archive
        orig = server.archive.get
        server.archive.get = lambda: arch

        client = _make_client()
        # (d) name of 61 characters returns 400
        resp = client.put(
            "/api/admin/unit/1",
            json={"name": "X" * 61},
            headers={"x-admin-token": ADMIN_TOKEN},
        )
        assert resp.status_code == 400, f"Expected 400 for 61-char name, got {resp.status_code}"

        # (e) set number 0 returns 400
        resp = client.put(
            "/api/admin/unit/0",
            json={"name": "Zed"},
            headers={"x-admin-token": ADMIN_TOKEN},
        )
        assert resp.status_code == 400, f"Expected 400 for set_no=0, got {resp.status_code}"
    finally:
        server.archive.get = orig
        arch.close()


def test_admin_unit_per_unit_get():
    """GET of /api/fleet/958 shows the name stored for 958 after a PUT."""
    arch, tmp_path = _temp_archive()
    try:
        # Monkeypatch archive.get to return our temp archive
        orig = server.archive.get
        server.archive.get = lambda: arch

        client = _make_client()
        # First PUT to set name for set_no 958
        resp = client.put(
            "/api/admin/unit/958",
            json={"name": "Zed", "note": "n"},
            headers={"x-admin-token": ADMIN_TOKEN},
        )
        assert resp.status_code == 200, f"Expected 200, got {resp.status_code}"

        # GET per-unit path
        got = client.get("/api/fleet/958").json()
        assert got["name"] == "Zed", f"Expected name 'Zed', got {got}"
    finally:
        server.archive.get = orig
        arch.close()


if __name__ == "__main__":
    count = 0
    tests = [
        test_admin_unit_no_token,
        test_admin_unit_with_token,
        test_admin_unit_overlength_and_number,
        test_admin_unit_per_unit_get,
    ]
    for t in tests:
        try:
            t()
            count += 1
            print(f"PASS: {t.__name__}")
        except AssertionError as e:
            print(f"FAIL: {t.__name__} -- {e}")
        except Exception as e:
            print(f"ERROR: {t.__name__} -- {type(e).__name__}: {e}")
    print(f"Real assertion count: {count}")