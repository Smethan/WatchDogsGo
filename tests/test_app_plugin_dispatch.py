"""Plugin menu actions must never take the whole app down."""

from types import SimpleNamespace as NS

import watchdogs.app as appmod
from test_wardrive import game, loot  # noqa: F401  (pytest fixtures)


def test_plugin_action_exception_is_reported_and_contained(game, caplog):
    class Exploding:
        def explode(self):
            raise RuntimeError("kaboom")

    game._plugins = [Exploding()]

    with caplog.at_level("ERROR", logger="watchdogs.app"):
        # Before the fix this raised NameError: name 'log' is not defined,
        # which escaped update() and replaced the plugin's real error.
        game._execute_item("_p_0_explode", "_p_0_explode", "Exploding", [])

    assert game.msg.call_args.args == ("[PLUGIN] Error: kaboom", appmod.C_ERROR)
    assert any("Plugin dispatch error" in r.getMessage()
               and r.exc_info and "kaboom" in str(r.exc_info[1])
               for r in caplog.records)


def test_plugin_action_still_runs_normally(game):
    ran = []
    game._plugins = [NS(go=lambda: ran.append(True))]
    game._execute_item("_p_0_go", "_p_0_go", "Go", [])
    assert ran == [True]
    game.msg.assert_not_called()
