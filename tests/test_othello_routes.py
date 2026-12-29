import unittest
from pathlib import Path

from battle_games import othello


class OthelloRouteRenameTests(unittest.TestCase):
    def test_canonical_routes_use_othello(self):
        paths = {route.path for route in othello.router.routes}
        self.assertTrue({
            "/othello",
            "/othello/create",
            "/othello/{room_code}",
            "/othello/{room_code}/join",
            "/api/othello/{room_code}/state",
            "/othello/{room_code}/move",
            "/othello/{room_code}/resign",
        }.issubset(paths))
        self.assertEqual(othello.GAME.lobby_path, "/othello")
        self.assertEqual(othello.GAME.room_meta["path"], "/othello/")

    def test_legacy_game_routes_are_hidden_compatibility_aliases(self):
        legacy_paths = {
            "/game", "/game/create", "/game/{room_code}",
            "/game/{room_code}/join", "/api/game/{room_code}/state",
            "/game/{room_code}/move", "/game/{room_code}/resign",
        }
        routes = [route for route in othello.router.routes if route.path in legacy_paths]
        self.assertEqual({route.path for route in routes}, legacy_paths)
        self.assertTrue(all(route.include_in_schema is False for route in routes))

    def test_othello_template_and_links_use_canonical_urls(self):
        template_dir = Path(__file__).resolve().parents[1] / "templates"
        content = (template_dir / "othello.html").read_text(encoding="utf-8")
        self.assertFalse((template_dir / "game.html").exists())
        self.assertIn("/othello/create", content)
        self.assertIn("/api/othello/", content)
        self.assertNotIn("/game/", content)


if __name__ == "__main__":
    unittest.main()
