import contextlib
import io
import unittest

import httpx

from offerwall_postback_diagnostic import create_diagnostic_app


TOKEN = "D" * 48
PATH = f"/_temporary/offerwall-postback/{TOKEN}"


class OfferwallPostbackDiagnosticTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = create_diagnostic_app(TOKEN)(self._unexpected_downstream)
        self.transport = httpx.ASGITransport(app=self.app)

    async def _unexpected_downstream(self, scope, receive, send):
        raise AssertionError("diagnostic path reached the main application")

    async def request(self, method="POST", path=PATH, content=b"", content_type="application/x-www-form-urlencoded"):
        async with httpx.AsyncClient(transport=self.transport, base_url="http://isolated.test") as client:
            return await client.request(method, path, content=content, headers={"content-type": content_type})

    async def test_post_body_only_returns_names_and_no_values(self):
        response = await self.request(content=b"userId=private-user&status=credited&signature=secret-signature")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["body_keys"], ["signature", "status", "userId"])
        self.assertEqual(response.json()["query_keys"], [])
        self.assertNotIn("private-user", response.text)
        self.assertNotIn("secret-signature", response.text)

    async def test_query_only_returns_names_and_no_values(self):
        response = await self.request(path=PATH + "?user=private-user&sig=secret-signature")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["query_keys"], ["sig", "user"])
        self.assertEqual(response.json()["body_keys"], [])
        self.assertNotIn("private-user", response.text)
        self.assertNotIn("secret-signature", response.text)

    async def test_query_and_body_overlap_is_reported_without_values(self):
        response = await self.request(
            path=PATH + "?user=query-private",
            content=b"user=body-private&tx=transaction-private",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["keys_in_both"], ["user"])
        self.assertEqual(response.json()["body_keys"], ["tx", "user"])
        for value in ("query-private", "body-private", "transaction-private"):
            self.assertNotIn(value, response.text)

    async def test_duplicate_keys_are_reported_by_location(self):
        response = await self.request(
            path=PATH + "?user=one&user=two",
            content=b"tx=one&tx=two&status=credited",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["duplicate_query_keys"], ["user"])
        self.assertEqual(response.json()["duplicate_body_keys"], ["tx"])
        for value in ("one", "two", "credited"):
            self.assertNotIn(value, response.text)

    async def test_invalid_percent_encoding_is_fixed_error(self):
        response = await self.request(content=b"user=%ZZ")
        self.assertEqual((response.status_code, response.json()), (400, {"error": "invalid form encoding"}))
        self.assertNotIn("%ZZ", response.text)

    async def test_invalid_utf8_is_fixed_error(self):
        response = await self.request(content=b"user=%FF")
        self.assertEqual((response.status_code, response.json()), (400, {"error": "invalid form encoding"}))

    async def test_oversize_body_is_rejected_without_echo(self):
        response = await self.request(content=b"x=" + b"A" * (16 * 1024))
        self.assertEqual((response.status_code, response.json()), (413, {"error": "request too large"}))
        self.assertNotIn("A" * 128, response.text)

    async def test_invalid_content_type_is_fixed_error(self):
        response = await self.request(content=b"private-value", content_type="application/json")
        self.assertEqual((response.status_code, response.json()), (415, {"error": "unsupported content type"}))
        self.assertNotIn("private-value", response.text)

    async def test_non_post_method_is_rejected(self):
        response = await self.request(method="GET", path=PATH + "?sig=private-signature")
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.json()["method"], "GET")
        self.assertNotIn("private-signature", response.text)

    async def test_invalid_path_token_is_not_registered(self):
        with self.assertRaises(ValueError):
            create_diagnostic_app("short")

    async def test_request_shape_never_reaches_downstream(self):
        response = await self.request(content=b"field=value")
        self.assertEqual(response.status_code, 200)

    async def test_values_are_not_written_to_stdout_or_stderr(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            response = await self.request(
                path=PATH + "?sig=private-signature",
                content=b"userId=private-user&transactionId=private-tx",
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")
        for value in ("private-signature", "private-user", "private-tx"):
            self.assertNotIn(value, response.text)


if __name__ == "__main__":
    unittest.main()
