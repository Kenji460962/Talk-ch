import os
import unittest

os.environ.setdefault("FLASK_SECRET_KEY", "test-only-proxy-middleware-key-123456789")

from fastapi import APIRouter, FastAPI
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

import app as talk_ch


class ProxyMiddlewareRegistrationTests(unittest.TestCase):
    def test_application_remains_fastapi_and_accepts_late_router(self):
        self.assertIsInstance(talk_ch.app, FastAPI)

        test_app = FastAPI()
        test_app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="127.0.0.1")
        router = APIRouter()

        @router.get("/__test_late_router_registration__")
        async def late_route():
            return {"ok": True}

        test_app.include_router(router)
        self.assertIsInstance(test_app, FastAPI)
        self.assertEqual(len(router.routes), 1)

    def test_proxy_headers_middleware_is_registered_with_original_trust_scope(self):
        middleware = next(
            item for item in talk_ch.app.user_middleware
            if item.cls is ProxyHeadersMiddleware
        )
        self.assertEqual(middleware.kwargs.get("trusted_hosts"), "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
