"""Auth gates, upload safety, and cross-user isolation regressions."""

import base64
from io import BytesIO

import pytest


# --- Login gate ---

def test_pages_require_login(client):
    for path in ("/", "/outfits", "/calendar", "/ask", "/shop", "/add"):
        r = client.get(path)
        assert r.status_code == 302 and "/login" in r.headers["Location"], path


def test_uploads_require_login(client):
    # Regression: serve_upload used to be login-exempt, exposing body photos
    # and try-on renders to anyone with a URL.
    r = client.get("/static/uploads/whatever.png")
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_healthz_and_login_are_public(client):
    assert client.get("/healthz").status_code == 200
    assert client.get("/login").status_code == 200


def test_uploaded_images_are_cached_hard(app_module, logged_in):
    # Regression: uploaded/generated images had no Cache-Control at all, so the
    # browser re-fetched every one on every page load — painfully slow once the
    # catalog grew past a handful of garments. Filenames are minted fresh per
    # write (_unique_name()) and never reused, so long+immutable caching is safe.
    c, uid = logged_in
    (app_module.UPLOAD_DIR / "cache-test.png").write_bytes(b"fake-png-bytes")
    # Uploads are ownership-gated now — register the file as this user's.
    from database import set_body_photo
    set_body_photo(uid, "uploads/cache-test.png")
    r = c.get("/static/uploads/cache-test.png")
    assert r.status_code == 200
    assert r.headers["Cache-Control"] == "private, max-age=31536000, immutable"


def test_uploads_not_owned_by_user_404(app_module, logged_in):
    # A logged-in session alone isn't enough — the file must belong to the
    # requesting account, or a leaked filename would expose another user's
    # body photo / renders to anyone with an account.
    c, uid = logged_in
    (app_module.UPLOAD_DIR / "someone-elses.png").write_bytes(b"fake-png-bytes")
    r = c.get("/static/uploads/someone-elses.png")
    assert r.status_code == 404


def test_signup_creates_session_and_grants_access(client):
    r = client.post("/signup", data={
        "name": "Signup Flow User", "email": "signup-flow@example.com", "password": "correct-horse-battery",
    }, follow_redirects=False)
    assert r.status_code == 302
    assert client.get("/").status_code == 200


def test_signup_rejects_short_password(client):
    r = client.post("/signup", data={
        "name": "Short Pw User", "email": "short-pw@example.com", "password": "short",
    })
    assert r.status_code == 400
    assert "8 characters" in r.get_data(as_text=True)


def test_signup_rejects_duplicate_email(client):
    client.post("/signup", data={
        "name": "Dup User One", "email": "dup@example.com", "password": "correct-horse-battery",
    })
    r = client.post("/signup", data={
        "name": "Dup User Two", "email": "dup@example.com", "password": "correct-horse-battery",
    })
    assert r.status_code == 409
    assert "already exists" in r.get_data(as_text=True)


def test_login_with_correct_password_succeeds(client):
    client.post("/signup", data={
        "name": "Login Pw User", "email": "login-pw@example.com", "password": "correct-horse-battery",
    })
    client.get("/logout")
    r = client.post("/login", data={"email": "login-pw@example.com", "password": "correct-horse-battery"},
                     follow_redirects=False)
    assert r.status_code == 302
    assert client.get("/").status_code == 200


def test_login_with_wrong_password_rejected(client):
    client.post("/signup", data={
        "name": "Wrong Pw User", "email": "wrong-pw@example.com", "password": "correct-horse-battery",
    })
    client.get("/logout")
    r = client.post("/login", data={"email": "wrong-pw@example.com", "password": "not-the-password"})
    assert r.status_code == 401
    assert client.get("/").status_code == 302  # still logged out


def test_login_unknown_email_rejected_generically(client):
    r = client.post("/login", data={"email": "nobody@example.com", "password": "whatever123"})
    assert r.status_code == 401
    assert "Invalid email or password" in r.get_data(as_text=True)


# --- Legacy account migration ---

def test_legacy_session_redirected_to_secure_account(legacy_logged_in):
    c, uid = legacy_logged_in
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 302 and "/secure-account" in r.headers["Location"]


def test_legacy_session_can_reach_logout_and_secure_page_directly(legacy_logged_in):
    c, uid = legacy_logged_in
    assert c.get("/secure-account").status_code == 200
    assert c.get("/logout").status_code == 302


def test_securing_legacy_account_grants_normal_access(legacy_logged_in):
    c, uid = legacy_logged_in
    r = c.post("/secure-account", data={"email": "secured@example.com", "password": "correct-horse-battery"},
               follow_redirects=False)
    assert r.status_code == 302 and "/secure-account" not in r.headers["Location"]
    assert c.get("/").status_code == 200


# --- Forgot / reset password ---

def test_forgot_password_always_returns_generic_success(client):
    r = client.post("/forgot-password", data={"email": "nobody-at-all@example.com"})
    assert r.status_code == 200
    assert "we&#39;ve sent" in r.get_data(as_text=True).lower() or "we've sent" in r.get_data(as_text=True).lower()


def test_reset_password_with_invalid_token_rejected(client):
    r = client.get("/reset-password/not-a-real-token")
    assert r.status_code == 200
    assert "invalid or has expired" in r.get_data(as_text=True)


def test_reset_password_flow_end_to_end(client, app_module):
    client.post("/signup", data={
        "name": "Reset Flow User", "email": "reset-flow@example.com", "password": "correct-horse-battery",
    })
    client.get("/logout")
    user = app_module.get_user_by_email("reset-flow@example.com")
    # Tokens are bound to the current password hash so a completed reset
    # invalidates them (see _pw_fingerprint) — build one the way the app does.
    token = app_module._reset_serializer.dumps(
        {"uid": user["id"], "v": app_module._pw_fingerprint(user["password_hash"])}
    )
    r = client.post(f"/reset-password/{token}", data={"password": "new-correct-horse"}, follow_redirects=False)
    assert r.status_code == 302
    r2 = client.post("/login", data={"email": "reset-flow@example.com", "password": "new-correct-horse"},
                      follow_redirects=False)
    assert r2.status_code == 302
    # The same token must be dead now — the password hash it was bound to changed.
    r3 = client.get(f"/reset-password/{token}")
    assert "invalid or has expired" in r3.get_data(as_text=True)


# --- Google sign-in ---

def test_google_signin_disambiguates_colliding_display_name(client, app_module, monkeypatch):
    # Regression: create_user_google() used to be called with no try/except in
    # google_callback's fresh-signup branch — a Google account whose display
    # name collided (case-insensitively) with an existing user's name raised
    # NameTaken uncaught, 500ing instead of just creating the account under a
    # disambiguated name (the user has no form field to fix Google's name).
    client.post("/signup", data={
        "name": "Name Collision User", "email": "original-owner@example.com", "password": "correct-horse-battery",
    })
    client.get("/logout")

    class FakeGoogleOAuth:
        def authorize_access_token(self):
            return {"id_token": "fake"}

        def parse_id_token(self, token, nonce=None):
            return {
                "sub": "google-sub-collision-1", "email": "name-collision@example.com",
                "email_verified": True, "name": "Name Collision User",
            }

    monkeypatch.setattr(app_module, "google_oauth", FakeGoogleOAuth())
    r = client.get("/auth/google/callback", follow_redirects=False)
    assert r.status_code == 302 and "/login" not in r.headers["Location"]

    new_user = app_module.get_user_by_email("name-collision@example.com")
    assert new_user is not None
    assert new_user["name"] != "Name Collision User"  # disambiguated, not a collision
    assert new_user["name"].startswith("Name Collision User (")


# --- Admin: merge one account's data onto another ---

def test_admin_merge_user_requires_correct_code(client, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "ACCESS_CODE", "correct-code")
    r = client.post("/admin/merge-user", data={"code": "wrong-code", "from_user_id": "1", "to_user_id": "2"})
    assert r.status_code == 403


def test_admin_merge_user_moves_wardrobe_data(client, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "ACCESS_CODE", "correct-code")
    from database import (
        add_garment, add_outfit, log_outfit, save_style_profile, add_wishlist_item,
        add_tryon_history, set_body_photo, get_all_garments, get_style_profile,
        get_wishlist_items, get_tryon_history, get_calendar, get_user,
    )

    old = app_module.create_user_password("Old Name User", "old-name-user@example.com", "x")
    new = app_module.create_user_password("New Name User", "new-name-user@example.com", "x")

    add_garment(old["id"], "Test Jacket", "jacket", "navy", "", "", "", [], "", "")
    outfit_id = add_outfit(old["id"], "Test Outfit", "casual", 5, "", [])
    log_outfit(old["id"], "2026-08-01", outfit_id, [], "")
    save_style_profile(old["id"], "Old user's style summary.")
    add_wishlist_item(old["id"], "Test Item", "$10", "Test Store", "http://example.com/x", "", "", "")
    add_tryon_history(old["id"], "uploads/fake.png", [])
    set_body_photo(old["id"], "uploads/fake-body.png")

    r = client.post("/admin/merge-user", data={
        "code": "correct-code", "from_user_id": str(old["id"]), "to_user_id": str(new["id"]),
    })
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["moved"]["garments"] == 1

    assert len(get_all_garments(new["id"])) == 1
    assert len(get_all_garments(old["id"])) == 0
    assert get_style_profile(new["id"])["summary"] == "Old user's style summary."
    assert len(get_wishlist_items(new["id"])) == 1
    assert len(get_tryon_history(new["id"])) == 1
    assert len(get_calendar(new["id"])) == 1
    assert get_user(new["id"])["body_photo_path"] == "uploads/fake-body.png"


# --- Upload helpers ---

def test_safe_ext_whitelist(app_module):
    assert app_module._safe_ext("photo.jpg") == ".jpg"
    assert app_module._safe_ext("photo.PNG") == ".png"
    # Never persist active-content extensions
    assert app_module._safe_ext("evil.html") == ".jpg"
    assert app_module._safe_ext("evil.svg") == ".jpg"
    assert app_module._safe_ext("") == ".jpg"
    assert app_module._safe_ext(None) == ".jpg"


def test_delete_upload_refuses_paths_outside_uploads(app_module):
    from config import DATA_DIR
    # A real file under DATA_DIR but NOT under uploads/ must survive
    target = DATA_DIR / "precious.txt"
    target.write_text("keep me")
    app_module._delete_upload("precious.txt")
    app_module._delete_upload("../precious.txt")
    app_module._delete_upload("uploads/../precious.txt")
    assert target.is_file()
    # ...while a genuine upload is deleted
    inside = app_module.UPLOAD_DIR / "temp.png"
    inside.write_bytes(b"x")
    app_module._delete_upload("uploads/temp.png")
    assert not inside.exists()


# --- Add from a product link ---

class _FakeResponse:
    def __init__(self, content=b"", status_code=200, headers=None, is_redirect=False):
        self.content = content
        self.status_code = status_code
        self.headers = headers or {}
        self.is_redirect = is_redirect

    def iter_content(self, chunk_size):
        yield self.content

    def close(self):
        pass


_PRODUCT_HTML = b"""
<html><head>
  <meta property="og:image" content="https://shop.example.com/img.jpg">
  <meta property="og:title" content="Navy Oxford Shirt">
  <script type="application/ld+json">{"offers": {"price": "59.99", "priceCurrency": "USD"}}</script>
</head></html>
"""


def test_fetch_product_page_happy_path(monkeypatch):
    import link_import

    def fake_get(url, headers=None, timeout=None, stream=None, allow_redirects=None):
        if url == "https://shop.example.com/product":
            return _FakeResponse(content=_PRODUCT_HTML)
        if url == "https://shop.example.com/img.jpg":
            return _FakeResponse(content=b"fake-image-bytes", headers={"Content-Type": "image/jpeg"})
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(link_import.requests, "get", fake_get)
    monkeypatch.setattr(link_import.socket, "getaddrinfo",
                        lambda *a, **k: [(link_import.socket.AF_INET, link_import.socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))])

    result = link_import.fetch_product_page("https://shop.example.com/product")
    assert result["image_bytes"] == b"fake-image-bytes"
    assert result["title"] == "Navy Oxford Shirt"
    assert "59.99" in result["price"]


def test_fetch_product_page_no_image_raises(monkeypatch):
    import link_import

    def fake_get(url, headers=None, timeout=None, stream=None, allow_redirects=None):
        return _FakeResponse(content=b"<html><head><title>No Image Here</title></head></html>")

    monkeypatch.setattr(link_import.requests, "get", fake_get)
    monkeypatch.setattr(link_import.socket, "getaddrinfo",
                        lambda *a, **k: [(link_import.socket.AF_INET, link_import.socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))])

    with pytest.raises(link_import.LinkFetchError):
        link_import.fetch_product_page("https://shop.example.com/no-image")


def test_fetch_product_page_rejects_non_image_content_type(monkeypatch):
    import link_import

    def fake_get(url, headers=None, timeout=None, stream=None, allow_redirects=None):
        if url == "https://shop.example.com/product":
            return _FakeResponse(content=_PRODUCT_HTML)
        return _FakeResponse(content=b"<html>not an image</html>", headers={"Content-Type": "text/html"})

    monkeypatch.setattr(link_import.requests, "get", fake_get)
    monkeypatch.setattr(link_import.socket, "getaddrinfo",
                        lambda *a, **k: [(link_import.socket.AF_INET, link_import.socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))])

    with pytest.raises(link_import.LinkFetchError):
        link_import.fetch_product_page("https://shop.example.com/product")


def test_assert_public_host_blocks_private_ips(monkeypatch):
    # SSRF guard — this fetches whatever URL a logged-in user pastes, so it
    # must never be able to reach internal/private addresses.
    import link_import
    for ip in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254"):
        monkeypatch.setattr(link_import.socket, "getaddrinfo",
                            lambda *a, ip=ip, **k: [(link_import.socket.AF_INET, link_import.socket.SOCK_STREAM, 6, "", (ip, 0))])
        with pytest.raises(link_import.LinkFetchError):
            link_import._assert_public_host("http://evil.example.com/")


def test_garment_from_link_job_isolates_the_garment_via_gemini(app_module, logged_in, monkeypatch):
    # Regression: the raw scraped product photo is often a model wearing the
    # whole outfit (e.g. a pants product page whose og:image shows someone
    # wearing pants + a shirt + shoes) — this must run through the same Gemini
    # isolation photo-import uses (reconstruct_garment), not be handed to the
    # form as-is.
    import time as _time
    c, uid = logged_in
    monkeypatch.setattr(app_module, "GEMINI_API_KEY", "fake")
    monkeypatch.setattr(app_module, "fetch_product_page", lambda url: {
        "image_bytes": b"raw-model-photo", "title": "Slim Chino Pants", "price": "$59.99", "source_url": url,
    })
    monkeypatch.setattr(app_module, "cutout_cached", lambda photo_bytes, desc: False)
    calls = []

    def fake_reconstruct(photo_bytes, desc):
        calls.append((photo_bytes, desc))
        return b"isolated-pants-cutout"

    monkeypatch.setattr(app_module, "reconstruct_garment", fake_reconstruct)
    billed = []
    monkeypatch.setattr(app_module, "record_image_event", lambda uid, kind: billed.append((uid, kind)))

    r = c.post("/garments/from-link", data={"url": "https://shop.example.com/pants"})
    assert r.status_code == 200
    job_id = r.get_json()["job_id"]

    body = {"status": "running"}
    for _ in range(50):
        body = c.get(f"/garments/from-link/{job_id}/status").get_json()
        if body["status"] != "running":
            break
        _time.sleep(0.05)
    assert body["status"] == "done"
    assert base64.b64decode(body["image_b64"]) == b"isolated-pants-cutout"
    assert body["title"] == "Slim Chino Pants"
    # reconstruct_garment got the raw scraped photo + the scraped title as the
    # description — not the raw photo saved through untouched.
    assert calls == [(b"raw-model-photo", "Slim Chino Pants")]
    assert len(billed) == 1


def test_garment_from_link_job_surfaces_fetch_error(app_module, logged_in, monkeypatch):
    import time as _time
    c, uid = logged_in
    monkeypatch.setattr(app_module, "GEMINI_API_KEY", "fake")

    def raise_error(url):
        raise app_module.LinkFetchError("Couldn't find a product photo on that page — try pasting a screenshot instead.")

    monkeypatch.setattr(app_module, "fetch_product_page", raise_error)
    r = c.post("/garments/from-link", data={"url": "https://shop.example.com/x"})
    assert r.status_code == 200
    job_id = r.get_json()["job_id"]

    body = {"status": "running"}
    for _ in range(50):
        body = c.get(f"/garments/from-link/{job_id}/status").get_json()
        if body["status"] != "running":
            break
        _time.sleep(0.05)
    assert body["status"] == "error"
    assert "screenshot" in body["error"]


def test_garment_from_link_requires_gemini_key(app_module, logged_in, monkeypatch):
    c, uid = logged_in
    monkeypatch.setattr(app_module, "GEMINI_API_KEY", None)
    r = c.post("/garments/from-link", data={"url": "https://shop.example.com/x"})
    assert r.status_code == 503


def test_garment_from_link_route_requires_login(client):
    r = client.post("/garments/from-link", data={"url": "https://shop.example.com/x"})
    assert r.status_code == 302 and "/login" in r.headers["Location"]


# --- Cost caps ---

def test_daily_user_cap_blocks(app_module):
    from database import get_or_create_user, record_image_event
    from config import DAILY_USER_CAP
    user = get_or_create_user("Cap Test User")
    assert app_module._cap_blocked(user["id"]) is None or "limit" in app_module._cap_blocked(user["id"])
    for _ in range(DAILY_USER_CAP):
        record_image_event(user["id"], "cutout")
    msg = app_module._cap_blocked(user["id"])
    assert msg and "limit" in msg


# --- Error log (500s recorded outside Railway's console logs) ---

def test_log_error_and_get_recent_errors(app_module):
    from database import log_error, get_recent_errors
    log_error(endpoint="/test", error_type="ValueError", error_message="boom",
              traceback="line 1\nline 2", user_id=1)
    errors = get_recent_errors(limit=5)
    assert errors[0]["endpoint"] == "/test"
    assert errors[0]["error_type"] == "ValueError"
    assert errors[0]["error_message"] == "boom"
    assert errors[0]["traceback"] == "line 1\nline 2"
    assert errors[0]["user_id"] == 1


def test_server_error_handler_records_full_traceback(app_module):
    # The errorhandler(500) path — genuinely unhandled exceptions — gets the
    # full traceback, unlike the after_request catch-all below.
    with app_module.app.test_request_context("/some/path"):
        try:
            raise ValueError("kaboom")
        except ValueError as e:
            app_module._server_error(e)
    from database import get_recent_errors
    errors = get_recent_errors(limit=1)
    assert errors[0]["endpoint"] == "/some/path"
    assert errors[0]["error_type"] == "ValueError"
    assert "kaboom" in errors[0]["error_message"]
    assert "ValueError" in errors[0]["traceback"]
    assert "kaboom" in errors[0]["traceback"]


def test_route_500_logs_details_but_returns_generic_message(app_module, logged_in, monkeypatch):
    # Routes that catch their own exception log the real type + traceback via
    # _internal_error() but must return a GENERIC message — raw str(e) used to
    # leak SDK/internal details to the client.
    c, uid = logged_in
    monkeypatch.setattr(app_module, "ANTHROPIC_API_KEY", "fake")

    def raise_error(photo_bytes):
        raise RuntimeError("autotag exploded")

    monkeypatch.setattr(app_module, "autotag_garment", raise_error)
    r = c.post("/garments/autotag", data={'image': (BytesIO(b"fake"), 'x.jpg')},
               content_type='multipart/form-data')
    assert r.status_code == 500
    assert "autotag exploded" not in r.get_data(as_text=True)  # no internal detail leaked

    from database import get_recent_errors
    errors = get_recent_errors(limit=1)
    assert errors[0]["endpoint"] == "/garments/autotag"
    assert errors[0]["error_type"] == "RuntimeError"
    assert "autotag exploded" in errors[0]["error_message"]
    assert "autotag exploded" in errors[0]["traceback"]


def test_manual_500_response_gets_logged_via_after_request(app_module, logged_in):
    # The after_request catch-all still covers any route that manually returns
    # (jsonify(...), 500) without logging — no exception propagates, so
    # errorhandler(500) never fires for those.
    from flask import jsonify as _jsonify
    with app_module.app.test_request_context("/manual/500"):
        resp = app_module.app.make_response((_jsonify({"error": "manual failure"}), 500))
        app_module._log_any_500(resp)

    from database import get_recent_errors
    errors = get_recent_errors(limit=1)
    assert errors[0]["endpoint"] == "/manual/500"
    assert errors[0]["error_type"] == "HTTPError"
    assert "manual failure" in errors[0]["error_message"]
    assert errors[0]["traceback"] == ""  # no traceback available at this layer


def test_admin_errors_requires_correct_code(client, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "ACCESS_CODE", "correct-code")
    r = client.get("/admin/errors?code=wrong-code")
    assert r.status_code == 403


def test_admin_errors_json_view(client, app_module, monkeypatch):
    from database import log_error
    log_error(endpoint="/x", error_type="ValueError", error_message="findable error", traceback="", user_id=None)
    monkeypatch.setattr(app_module, "ACCESS_CODE", "correct-code")
    r = client.get("/admin/errors?code=correct-code&format=json")
    assert r.status_code == 200
    assert any(e["error_message"] == "findable error" for e in r.get_json()["errors"])


def test_admin_errors_html_view(client, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "ACCESS_CODE", "correct-code")
    r = client.get("/admin/errors?code=correct-code")
    assert r.status_code == 200
    assert b"Error Log" in r.data


# --- Gemini call timing ---

def test_reconstruct_garment_records_timing(app_module, monkeypatch):
    # Exercises the real imagegen.reconstruct_garment, not a mock of it at the
    # app layer — that would bypass the new instrumentation entirely.
    import imagegen
    monkeypatch.setattr(imagegen, "_cache_get", lambda key: None)
    monkeypatch.setattr(imagegen, "_cache_put", lambda key, data: None)
    monkeypatch.setattr(imagegen, "_reconstruct_once", lambda photo_bytes, desc: b"fake-png")
    monkeypatch.setattr(imagegen, "_cutout_ok", lambda png: True)  # good on the first try — no retry
    monkeypatch.setattr(imagegen, "CUTOUT_RETRY", True)

    png = imagegen.reconstruct_garment(b"fake-photo-timing-1", "a shirt")
    assert png == b"fake-png"

    from database import get_gemini_timing_summary
    summary = get_gemini_timing_summary()
    assert any(row["kind"] == "cutout" for row in summary["by_kind"])
    assert summary["recent"][0]["kind"] == "cutout"
    assert summary["recent"][0]["retried"] == 0
    assert summary["recent"][0]["duration_ms"] >= 0


def test_reconstruct_garment_records_retry_flag(app_module, monkeypatch):
    import imagegen
    monkeypatch.setattr(imagegen, "_cache_get", lambda key: None)
    monkeypatch.setattr(imagegen, "_cache_put", lambda key, data: None)
    monkeypatch.setattr(imagegen, "_reconstruct_once", lambda photo_bytes, desc: b"fake-png")
    monkeypatch.setattr(imagegen, "_cutout_ok", lambda png: False)  # always "bad" -> forces the retry path
    monkeypatch.setattr(imagegen, "CUTOUT_RETRY", True)

    imagegen.reconstruct_garment(b"fake-photo-timing-2", "pants")

    from database import get_gemini_timing_summary
    summary = get_gemini_timing_summary()
    assert summary["recent"][0]["retried"] == 1


def test_reconstruct_garment_cache_hit_skips_timing(app_module, monkeypatch):
    import imagegen
    monkeypatch.setattr(imagegen, "_cache_get", lambda key: b"cached-png")
    called = []
    monkeypatch.setattr(imagegen, "_reconstruct_once", lambda photo_bytes, desc: called.append(1))

    png = imagegen.reconstruct_garment(b"fake-photo-timing-3", "shoes")
    assert png == b"cached-png"
    assert called == []  # never even attempted a real generation


def test_admin_timing_requires_correct_code(client, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "ACCESS_CODE", "correct-code")
    r = client.get("/admin/timing?code=wrong-code")
    assert r.status_code == 403


def test_admin_timing_json_view(client, app_module, monkeypatch):
    from database import record_gemini_timing
    record_gemini_timing("cutout", 5000, False)
    monkeypatch.setattr(app_module, "ACCESS_CODE", "correct-code")
    r = client.get("/admin/timing?code=correct-code&format=json")
    assert r.status_code == 200
    assert any(row["kind"] == "cutout" for row in r.get_json()["by_kind"])


def test_admin_timing_html_view(client, app_module, monkeypatch):
    monkeypatch.setattr(app_module, "ACCESS_CODE", "correct-code")
    r = client.get("/admin/timing?code=correct-code")
    assert r.status_code == 200
    assert b"Gemini Call Timing" in r.data


# --- Friendly Gemini errors ---

def test_friendly_gemini_error_mapping(app_module):
    f = app_module._friendly_gemini_error
    assert "busy" in f(Exception("429 RESOURCE_EXHAUSTED quota"))
    assert "unavailable" in f(Exception("403 permission denied on billing"))
    assert "couldn't be processed" in f(Exception("blocked by safety filters"))
    assert "failed" in f(Exception("some novel explosion"))


# --- Cross-user isolation (regression for the outfit/calendar write hole) ---

def _add_garment_for(uid, name):
    from database import add_garment
    return add_garment(user_id=uid, name=name, type_="shirt", color="blue",
                       brand="", fit="", occasion="", tags=[], image_path="",
                       notes="")


def test_outfit_cannot_attach_foreign_garments():
    from database import get_or_create_user, add_outfit, get_outfits, get_garment
    victim = get_or_create_user("Victim User")["id"]
    attacker = get_or_create_user("Attacker User")["id"]
    vg = _add_garment_for(victim, "Victim Shirt")
    ag = _add_garment_for(attacker, "Attacker Shirt")

    oid = add_outfit(attacker, "steal", "", 0, "", [vg, ag, 999999, "junk"])
    outs = [o for o in get_outfits(attacker) if o["id"] == oid]
    names = [g["name"] for g in outs[0]["garments"]]
    assert names == ["Attacker Shirt"], names
    # Victim's worn_count untouched by the attempt
    assert get_garment(vg, victim)["worn_count"] == 0


def test_calendar_cannot_log_foreign_garments_or_outfits():
    from database import (get_or_create_user, add_outfit, log_outfit,
                         get_calendar, get_garment)
    victim = get_or_create_user("Victim User")["id"]
    attacker = get_or_create_user("Attacker User")["id"]
    vg = _add_garment_for(victim, "Victim Jacket")
    ag = _add_garment_for(attacker, "Attacker Jacket")
    victim_outfit = add_outfit(victim, "vfit", "", 0, "", [vg])

    log_outfit(attacker, "2026-07-18", victim_outfit, [vg, ag], "")
    logs = [l for l in get_calendar(attacker) if l["date"] == "2026-07-18"]
    assert logs and logs[0]["garment_ids"] == [ag]
    assert logs[0]["outfit_id"] is None  # foreign outfit id rejected
    assert get_garment(vg, victim)["worn_count"] == 0  # saving an outfit no longer bumps; attacker's log didn't either


def test_calendar_relog_corrects_worn_count():
    from database import get_or_create_user, log_outfit, get_garment
    uid = get_or_create_user("Relog User")["id"]
    g1 = _add_garment_for(uid, "First")
    g2 = _add_garment_for(uid, "Second")
    log_outfit(uid, "2026-07-01", None, [g1], "")
    log_outfit(uid, "2026-07-01", None, [g2], "")  # correction replaces the day
    assert get_garment(g1, uid)["worn_count"] == 0
    assert get_garment(g2, uid)["worn_count"] == 1


def test_calendar_requires_date(logged_in):
    c, uid = logged_in
    r = c.post("/calendar", json={"garment_ids": []})
    assert r.status_code == 400


# --- Background photo-analyze jobs (regression: tab backgrounding used to kill
# the in-flight Gemini call; the work now runs server-side and is polled) ---

def test_photo_analyze_job_runs_and_can_be_polled(app_module, logged_in, monkeypatch):
    import time as _time
    c, uid = logged_in
    monkeypatch.setattr(app_module, "ANTHROPIC_API_KEY", "fake")
    monkeypatch.setattr(app_module, "OPTIN_CUTOUTS", True)  # skips Gemini reconstruction — just exercises the job plumbing
    monkeypatch.setattr(app_module, "detect_garments_in_photo",
                         lambda photo_bytes: [{"name": "Test Shirt", "type": "shirt", "color": "blue"}])

    r = c.post("/add/photo/analyze", data={'image': (BytesIO(b"fake-bytes"), 'photo.jpg')},
               content_type='multipart/form-data')
    assert r.status_code == 200
    job_id = r.get_json()["job_id"]

    body = {"status": "running"}
    for _ in range(50):
        body = c.get(f"/add/photo/analyze/{job_id}/status").get_json()
        if body["status"] != "running":
            break
        _time.sleep(0.05)
    assert body["status"] == "done"
    assert body["garments"][0]["name"] == "Test Shirt"


def test_photo_analyze_job_reconstructs_eager_cutouts_in_parallel(app_module, logged_in, monkeypatch):
    # Regression: the eager-cutout loop (OPTIN_CUTOUTS=False, the default) used
    # to reconstruct each detected garment's cutout sequentially. Now they run
    # concurrently via a ThreadPoolExecutor — this checks each garment still
    # gets its own correct result (no cross-thread mixing) and each billed item
    # is still recorded exactly once against the cost cap.
    import time as _time
    c, uid = logged_in
    monkeypatch.setattr(app_module, "ANTHROPIC_API_KEY", "fake")
    monkeypatch.setattr(app_module, "GEMINI_API_KEY", "fake")
    monkeypatch.setattr(app_module, "OPTIN_CUTOUTS", False)
    detected = [
        {"name": "Shirt", "type": "shirt", "color": "blue"},
        {"name": "Pants", "type": "pants", "color": "black"},
        {"name": "Shoes", "type": "shoes", "color": "white"},
    ]
    monkeypatch.setattr(app_module, "detect_garments_in_photo", lambda photo_bytes: detected)
    monkeypatch.setattr(app_module, "cutout_cached", lambda photo_bytes, desc: False)
    monkeypatch.setattr(app_module, "reconstruct_garment", lambda photo_bytes, desc: f"png-for-{desc}".encode())
    billed = []
    monkeypatch.setattr(app_module, "record_image_event", lambda uid, kind: billed.append((uid, kind)))

    r = c.post("/add/photo/analyze", data={'image': (BytesIO(b"fake-bytes"), 'photo.jpg')},
               content_type='multipart/form-data')
    assert r.status_code == 200
    job_id = r.get_json()["job_id"]

    body = {"status": "running"}
    for _ in range(50):
        body = c.get(f"/add/photo/analyze/{job_id}/status").get_json()
        if body["status"] != "running":
            break
        _time.sleep(0.05)
    assert body["status"] == "done"
    garments = body["garments"]
    assert len(garments) == 3
    for g in garments:
        expected_desc = f"{g['color']}, {g['name']}"
        assert base64.b64decode(g["cutout_b64"]) == f"png-for-{expected_desc}".encode()
    assert len(billed) == 3


def test_photo_analyze_status_unknown_job_404(logged_in):
    c, uid = logged_in
    assert c.get("/add/photo/analyze/not-a-real-job/status").status_code == 404


def test_photo_analyze_status_rejects_foreign_job(app_module, logged_in):
    from database import get_or_create_user
    c, uid = logged_in
    other_uid = get_or_create_user("Other Photo User")["id"]
    job_id = "some-other-users-job"
    with app_module._photo_jobs_lock:
        app_module._photo_jobs[job_id] = {"status": "done", "user_id": other_uid, "created_at": 0, "garments": []}
    r = c.get(f"/add/photo/analyze/{job_id}/status")
    assert r.status_code == 404


# --- Background try-on jobs (same rationale as photo-analyze, above) ---

def _make_test_image(app_module, name):
    from PIL import Image
    path = app_module.UPLOAD_DIR / name
    Image.new('RGB', (10, 10), color='red').save(path)
    return f"uploads/{name}"


def _setup_tryon_garment(app_module, uid, suffix):
    from database import add_garment, set_body_photo
    body_rel = _make_test_image(app_module, f"body_{uid}_{suffix}.png")
    set_body_photo(uid, body_rel)
    garment_rel = _make_test_image(app_module, f"garment_{uid}_{suffix}.png")
    gid = add_garment(user_id=uid, name="Test Shirt", type_="shirt", color="blue",
                      brand="", fit="", occasion="", tags=[], image_path=garment_rel, notes="")
    return body_rel, gid


def test_tryon_job_runs_and_can_be_polled(app_module, logged_in, monkeypatch):
    import time as _time
    c, uid = logged_in
    monkeypatch.setattr(app_module, "GEMINI_API_KEY", "fake")
    monkeypatch.setattr(app_module, "tryon", lambda body, pngs, names: b"fake-png-bytes")
    _, gid = _setup_tryon_garment(app_module, uid, "poll")

    r = c.post("/suggest/tryon", json={"garment_ids": [gid]})
    assert r.status_code == 200
    job_id = r.get_json()["job_id"]

    result = {"status": "running"}
    for _ in range(50):
        result = c.get(f"/suggest/tryon/{job_id}/status").get_json()
        if result["status"] != "running":
            break
        _time.sleep(0.05)
    assert result["status"] == "done"
    assert result["url"].startswith("/static/uploads/tryon_")


def test_tryon_status_unknown_job_404(logged_in):
    c, uid = logged_in
    assert c.get("/suggest/tryon/not-a-real-job/status").status_code == 404


def test_tryon_status_rejects_foreign_job(app_module, logged_in):
    from database import get_or_create_user
    c, uid = logged_in
    other_uid = get_or_create_user("Other Tryon User")["id"]
    job_id = "some-other-users-tryon-job"
    with app_module._tryon_jobs_lock:
        app_module._tryon_jobs[job_id] = {"status": "done", "user_id": other_uid, "created_at": 0, "url": "/static/x.png"}
    r = c.get(f"/suggest/tryon/{job_id}/status")
    assert r.status_code == 404


def test_tryon_cache_hit_resolves_without_a_job(app_module, logged_in, monkeypatch):
    c, uid = logged_in
    monkeypatch.setattr(app_module, "GEMINI_API_KEY", "fake")
    body_rel, gid = _setup_tryon_garment(app_module, uid, "cache")

    image_path = app_module.get_garment(gid, uid)["image_path"]
    key = app_module._tryon_key(uid, body_rel, [gid], [image_path])
    cached_rel = f"uploads/{app_module._unique_name('tryon_', '.png')}"
    (app_module.DATA_DIR / cached_rel).write_bytes(b"fake-cached-png")
    app_module._tryon_cache[key] = cached_rel

    r = c.post("/suggest/tryon", json={"garment_ids": [gid]})
    assert r.status_code == 200
    body = r.get_json()
    assert body.get("cached") is True
    assert "job_id" not in body


def test_tryon_cache_misses_after_garment_photo_changes(app_module, logged_in, monkeypatch):
    # Regression: the cache was keyed by garment ids only, so replacing a
    # garment's photo kept serving the render of the old photo.
    c, uid = logged_in
    monkeypatch.setattr(app_module, "GEMINI_API_KEY", "fake")
    body_rel, gid = _setup_tryon_garment(app_module, uid, "photo-swap")
    old_path = app_module.get_garment(gid, uid)["image_path"]
    cached_rel = f"uploads/{app_module._unique_name('tryon_', '.png')}"
    (app_module.DATA_DIR / cached_rel).write_bytes(b"stale-render")
    app_module._tryon_cache[app_module._tryon_key(uid, body_rel, [gid], [old_path])] = cached_rel

    new_rel = app_module._save_image(_jpeg_bytes(), "swap_", "new.jpg")
    app_module.update_garment(gid, uid, image_path=new_rel)
    monkeypatch.setattr(app_module.threading, "Thread", lambda *a, **k: type("T", (), {"start": lambda self: None})())

    r = c.post("/suggest/tryon", json={"garment_ids": [gid]})
    assert r.status_code == 200
    assert "job_id" in r.get_json(), "a new photo must not hit the old render's cache entry"


def test_calendar_rejects_malformed_date(logged_in):
    c, _ = logged_in
    r = c.post("/calendar", json={"date": "not-a-date", "garment_ids": []})
    assert r.status_code == 400


def test_session_for_deleted_user_is_cleared(app_module):
    with app_module.app.test_client() as c:
        with c.session_transaction() as s:
            s["user_id"] = 987654321
        r = c.get("/")
        assert r.status_code == 302 and "/login" in r.headers["Location"]
        with c.session_transaction() as s:
            assert "user_id" not in s


def test_assert_public_host_blocks_cgnat_and_mapped(monkeypatch):
    import link_import
    for addr in ("100.64.0.1", "::ffff:127.0.0.1"):
        fam = link_import.socket.AF_INET6 if ":" in addr else link_import.socket.AF_INET
        monkeypatch.setattr(link_import.socket, "getaddrinfo",
                            lambda *a, _f=fam, _a=addr, **k: [(_f, link_import.socket.SOCK_STREAM, 6, "", (_a, 0))])
        with pytest.raises(link_import.LinkFetchError):
            link_import._assert_public_host("http://example.test/")


# --- Mobile speed + upload handling (thumbnails, upright photos, lighter import) ---

def _jpeg_bytes(size=(40, 20), orientation=None):
    from PIL import Image
    img = Image.new("RGB", size, (200, 30, 30))
    out = BytesIO()
    if orientation:
        exif = Image.Exif()
        exif[0x0112] = orientation
        img.save(out, format="JPEG", exif=exif)
    else:
        img.save(out, format="JPEG")
    return out.getvalue()


def test_save_image_rotates_upright_and_caps_size(app_module):
    # iPhone photos are stored sideways with an EXIF rotation tag (6 = rotate
    # 90°). Saved copies must be upright with the tag gone, and never larger
    # than _MAX_STORED_PX on a side.
    from PIL import Image
    rel = app_module._save_image(_jpeg_bytes((3000, 1500), orientation=6), "t_", "photo.jpg")
    img = Image.open(app_module.DATA_DIR / rel)
    assert rel.endswith(".jpg")
    assert img.size == (1000, 2000)          # rotated to portrait, then capped
    assert img.getexif().get(0x0112) is None


def test_save_image_keeps_undecodable_bytes_under_safe_extension(app_module):
    rel = app_module._save_image(b"<script>not an image</script>", "t_", "evil.html")
    assert rel.endswith(".jpg")
    assert (app_module.DATA_DIR / rel).read_bytes() == b"<script>not an image</script>"


def test_thumbnail_is_small_webp_owner_only_and_cleaned_up(app_module, logged_in):
    from PIL import Image
    from database import set_body_photo
    c, uid = logged_in
    rel = app_module._save_image(_jpeg_bytes((1200, 900)), "thumb_", "p.jpg")
    name = rel.split("/", 1)[1]

    assert c.get(f"/thumbs/160/{rel}").status_code == 404      # not this user's file yet
    set_body_photo(uid, rel)
    r = c.get(f"/thumbs/160/{rel}")
    assert r.status_code == 200
    assert r.mimetype == "image/webp"
    assert r.headers["Cache-Control"] == "private, max-age=31536000, immutable"
    assert max(Image.open(BytesIO(r.data)).size) == 160
    assert c.get(f"/thumbs/999/{rel}").status_code == 404      # only whitelisted sizes

    thumb = app_module._THUMB_DIR / "160" / f"{name}.webp"
    assert thumb.is_file()
    app_module._delete_upload(rel)
    assert not thumb.exists()


def test_thumbnail_requires_login(client):
    assert client.get("/thumbs/160/uploads/x.png").status_code == 302


def test_photo_analyze_keeps_photo_server_side_and_regenerates_by_job(app_module, logged_in, monkeypatch):
    # Regression: the eager result used to carry a full base64 copy of the
    # source photo per detected garment (tens of MB on a phone). The photo now
    # stays on the job and /add/photo/cutout regenerates from it by job id.
    import time as _time
    c, uid = logged_in
    monkeypatch.setattr(app_module, "ANTHROPIC_API_KEY", "fake")
    monkeypatch.setattr(app_module, "GEMINI_API_KEY", "fake")
    monkeypatch.setattr(app_module, "OPTIN_CUTOUTS", False)
    monkeypatch.setattr(app_module, "detect_garments_in_photo",
                        lambda photo_bytes: [{"name": "Shirt", "type": "shirt", "color": "blue"}])
    monkeypatch.setattr(app_module, "cutout_cached", lambda photo_bytes, desc: False)
    seen = []
    monkeypatch.setattr(app_module, "reconstruct_garment",
                        lambda photo_bytes, desc, force=False: seen.append((photo_bytes, force)) or b"png")
    monkeypatch.setattr(app_module, "record_image_event", lambda uid, kind: None)

    job_id = c.post("/add/photo/analyze", data={'image': (BytesIO(b"the-photo"), 'photo.jpg')},
                    content_type='multipart/form-data').get_json()["job_id"]
    body = {"status": "running"}
    for _ in range(50):
        body = c.get(f"/add/photo/analyze/{job_id}/status").get_json()
        if body["status"] != "running":
            break
        _time.sleep(0.05)
    assert body["status"] == "done"
    assert "crop_b64" not in body["garments"][0]
    assert "photo" not in body

    r = c.post("/add/photo/cutout", json={"job_id": job_id, "name": "Shirt", "regenerate": True})
    assert r.status_code == 200
    assert seen[-1] == (b"the-photo", True)
    assert c.post("/add/photo/cutout", json={"job_id": "nope", "name": "Shirt"}).status_code == 404


# --- Deleting outfits / calendar entries, and what counts as "worn" ---

def test_saving_an_outfit_does_not_count_as_wearing_it():
    from database import get_or_create_user, add_outfit, get_garment
    uid = get_or_create_user("Worn Count User")["id"]
    g = _add_garment_for(uid, "Unworn Shirt")
    add_outfit(uid, "look", "", 0, "", [g])
    assert get_garment(g, uid)["worn_count"] == 0


def test_delete_outfit_is_owner_only(logged_in):
    from database import get_or_create_user, add_outfit, get_outfits
    c, uid = logged_in
    other = get_or_create_user("Other Outfit User")["id"]
    mine = add_outfit(uid, "mine", "", 0, "", [])
    theirs = add_outfit(other, "theirs", "", 0, "", [])
    assert c.delete(f"/outfits/{mine}").status_code == 200
    assert c.delete(f"/outfits/{theirs}").status_code == 200   # no-op, not an error
    assert mine not in [o["id"] for o in get_outfits(uid)]
    assert theirs in [o["id"] for o in get_outfits(other)]


def test_delete_calendar_entry_reverts_worn_count_and_is_owner_only(logged_in):
    from database import get_or_create_user, log_outfit, get_calendar, get_garment
    c, uid = logged_in
    g = _add_garment_for(uid, "Logged Shirt")
    log_outfit(uid, "2026-03-03", None, [g], "")
    log_id = [l for l in get_calendar(uid) if l["date"] == "2026-03-03"][0]["id"]
    assert get_garment(g, uid)["worn_count"] == 1

    other = get_or_create_user("Other Calendar User")["id"]
    og = _add_garment_for(other, "Their Shirt")
    log_outfit(other, "2026-03-03", None, [og], "")
    other_log = [l for l in get_calendar(other) if l["date"] == "2026-03-03"][0]["id"]

    c.delete(f"/calendar/{other_log}")                       # someone else's entry: untouched
    assert get_garment(og, other)["worn_count"] == 1
    assert c.delete(f"/calendar/{log_id}").status_code == 200
    assert get_garment(g, uid)["worn_count"] == 0
    assert not [l for l in get_calendar(uid) if l["date"] == "2026-03-03"]


def test_export_requires_login(client):
    resp = client.get("/export/claude")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_export_lists_only_own_items(logged_in):
    from database import add_garment, add_wishlist_item, get_or_create_user
    c, uid = logged_in
    add_garment(uid, "Export Test Jeans", "jeans", "indigo", "TestBrand", "relaxed",
                "casual", [], "", "")
    add_wishlist_item(uid, "Export Test Coat", "$40", "", "", "", "", "")
    other = get_or_create_user("Someone Else Export")["id"]
    add_garment(other, "Not Mine Jacket", "jacket", "red", "", "", "", [], "", "")
    add_wishlist_item(other, "Not Mine Scarf", "$10", "", "", "", "", "")

    resp = c.get("/export/claude")
    assert resp.status_code == 200
    assert resp.mimetype == "text/plain"
    body = resp.get_data(as_text=True)
    assert "- Export Test Jeans · indigo · TestBrand · relaxed" in body
    assert "- Export Test Coat · $40" in body          # empty source skipped, no "·  ·"
    assert "Not Mine Jacket" not in body
    assert "Not Mine Scarf" not in body
