import hashlib
import hmac
import os
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from starlette.requests import Request

os.environ.setdefault("FLASK_SECRET_KEY", "isolated-test-key-012345678901234567890123456789")
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")

import app
import offerwall_gg_service


SECRET = "test-wall-link-secret-only"
PUBLIC_KEY = "a" * 32
OPAQUE_REF = "opaque-user-reference_1234567890"


def request_for_offerwall(member_id=42):
    return Request({
        "type": "http",
        "method": "GET",
        "path": "/offerwall",
        "headers": [],
        "query_string": b"",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
        "scheme": "http",
        "app": app.app,
        "session": {"member_id": member_id},
    })


class OfferwallGGWallTests(unittest.IsolatedAsyncioTestCase):
    def test_signed_url_uses_documented_canonical_fields(self):
        url = offerwall_gg_service.build_signed_wall_url(PUBLIC_KEY, OPAQUE_REF, SECRET)
        parsed = urlsplit(url)
        query = parse_qs(parsed.query)
        canonical = f"appId={PUBLIC_KEY}&userId={OPAQUE_REF}".encode()
        expected = hmac.new(SECRET.encode(), canonical, hashlib.sha256).hexdigest()

        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "offerwall.gg")
        self.assertEqual(parsed.path, f"/wall/{PUBLIC_KEY}")
        self.assertEqual(query, {"userId": [OPAQUE_REF], "signature": [expected]})
        self.assertNotIn(SECRET, url)

    def test_signed_url_rejects_invalid_placement_and_user_reference(self):
        with self.assertRaises(ValueError):
            offerwall_gg_service.build_signed_wall_url("bad", OPAQUE_REF, SECRET)
        with self.assertRaises(ValueError):
            offerwall_gg_service.build_signed_wall_url(PUBLIC_KEY, "42", SECRET)
        with self.assertRaises(ValueError):
            offerwall_gg_service.build_signed_wall_url(PUBLIC_KEY, OPAQUE_REF, "")

    async def test_offerwall_route_renders_opaque_signed_wall_and_keeps_adgem(self):
        with (
            patch.object(app, "OFFERWALL_GG_PUBLIC_KEY", PUBLIC_KEY),
            patch.object(app, "ADGEM_APP_ID", "adgem-test-app"),
            patch.object(app, "is_member_logged_in", return_value=True),
            patch.object(app, "get_member_public_id", new=AsyncMock(return_value="public-id")),
            patch.object(app, "is_banned_member_public_id", new=AsyncMock(return_value=False)),
            patch.object(app, "get_or_create_adgem_player_id", new=AsyncMock(return_value="adgem-player")),
            patch.object(offerwall_gg_service, "settings_from_env", return_value=offerwall_gg_service.Settings(
                secret_key=SECRET, currency_units_per_usd=None,
                points_per_usd=None, max_currency_amount=None,
            )),
            patch.object(offerwall_gg_service, "get_or_create_user_ref", new=AsyncMock(return_value=OPAQUE_REF)),
            patch.object(app, "execute_query", new=AsyncMock(return_value=[{"points": 9}])),
        ):
            response = await app.offerwall_page(request_for_offerwall())

        body = response.body.decode("utf-8")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Offerwall.GG", body)
        self.assertIn("AdGem", body)
        self.assertIn(OPAQUE_REF, body)
        self.assertNotIn("userId=42", body)
        self.assertNotIn(SECRET, body)
        self.assertIn("api.adgem.com/v1/wall", body)

    async def test_offerwall_route_keeps_existing_adgem_when_gg_is_unconfigured(self):
        with (
            patch.object(app, "OFFERWALL_GG_PUBLIC_KEY", ""),
            patch.object(app, "ADGEM_APP_ID", "adgem-test-app"),
            patch.object(app, "is_member_logged_in", return_value=True),
            patch.object(app, "get_member_public_id", new=AsyncMock(return_value="public-id")),
            patch.object(app, "is_banned_member_public_id", new=AsyncMock(return_value=False)),
            patch.object(app, "get_or_create_adgem_player_id", new=AsyncMock(return_value="adgem-player")),
            patch.object(app, "execute_query", new=AsyncMock(return_value=[{"points": 9}])),
        ):
            response = await app.offerwall_page(request_for_offerwall())

        body = response.body.decode("utf-8")
        self.assertEqual(response.status_code, 200)
        self.assertIn("api.adgem.com/v1/wall", body)
        self.assertNotIn("offerwall.gg/wall", body)


if __name__ == "__main__":
    unittest.main()
