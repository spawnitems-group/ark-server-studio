import unittest

import _core_helpers  # noqa: F401
from app.web import router
from app.web.router import ApiError, Request, route


@route("GET", "/api/_rt/servers/{sid}/backups")
def _lb(req):
    return req.params


@route("POST", "/api/_rt/servers/{sid}/backups")
def _cb(req):
    return "created"


class RouterTest(unittest.TestCase):
    def test_match(self):
        fn, params, exists = router.match("GET", "/api/_rt/servers/s_1/backups")
        self.assertIs(fn, _lb)
        self.assertEqual(params, {"sid": "s_1"})
        fn, _, _ = router.match("post", "/api/_rt/servers/s_1/backups/")
        self.assertIs(fn, _cb)

    def test_405_and_404(self):
        fn, _, exists = router.match("DELETE", "/api/_rt/servers/s_1/backups")
        self.assertIsNone(fn)
        self.assertTrue(exists)
        fn, _, exists = router.match("GET", "/api/_rt/servers/s_1/x")
        self.assertFalse(exists)
        fn, _, exists = router.match("GET", "/api/_rt/servers/a/b/backups")
        self.assertFalse(exists)

    def test_api_error(self):
        e = ApiError(409, "busy", message="Busy", sid="s")
        self.assertEqual(e.to_dict(), {"error": {"code": "busy", "key": "error.busy", "message": "Busy",
                                                 "params": {"sid": "s"}}})

    def test_body(self):
        self.assertEqual(router.body(Request("POST", "/", json={"a": 1}), "a"), {"a": 1})
        with self.assertRaises(ApiError):
            router.body(Request("POST", "/", json=[1]))
        with self.assertRaises(ApiError) as cm:
            router.body(Request("POST", "/", json={}), "a")
        self.assertEqual(cm.exception.status, 400)

    def test_api_modules_listed(self):
        self.assertIn("api_app", router.API_MODULES)
        self.assertIn(("GET", "/api/_rt/servers/{sid}/backups"), router.routes())


if __name__ == "__main__":
    unittest.main()
