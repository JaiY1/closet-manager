from database import add_garment, get_or_create_user


def test_export_requires_login(client):
    resp = client.get("/export/claude")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_export_lists_only_own_garments(app_module, logged_in):
    c, uid = logged_in
    add_garment(uid, "Export Test Jeans", "jeans", "indigo", "TestBrand", "relaxed",
                "casual", [], "", "")
    other = get_or_create_user("Someone Else Export")
    add_garment(other["id"], "Not Mine Jacket", "jacket", "red", "", "", "", [], "", "")

    resp = c.get("/export/claude")
    assert resp.status_code == 200
    assert resp.mimetype == "text/plain"
    body = resp.get_data(as_text=True)
    assert "## jeans" in body
    assert "Export Test Jeans · indigo · TestBrand · relaxed" in body
    assert "Not Mine Jacket" not in body
