import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import database
from cogs.unit_forecast import UnitForecastCog, autocomplete_character_unit
from cogs.unit_test import UnitTestCog
from services import tb_squads as squads_store, toon, toon_image, unit_aliases
from tg_bot import core, more, search
from web.routes import tb_squads


# Same ordered aliases across three surfaces. The site has a squad form, not a toon card.
ALIASES = ("млюк", "SLKR", "ГАС", "CAT", "гл рей")
UNITS = {
    "GRANDMASTERLUKE": ("Мастер-джедай Люк Скайуокер", "character", "Jedi Master Luke Skywalker"),
    "SUPREMELEADERKYLOREN": ("Верховный лидер Кайло Рен", "character", "Supreme Leader Kylo Ren"),
    "GENERALSKYWALKER": ("Генерал Скайуокер", "character", "General Skywalker"),
    "COMMANDERAHSOKA": ("Командир Асока Тано", "character", "Commander Ahsoka Tano"),
    "GLREY": ("Рей", "character", "Rey"),
}
ALLY_CODE = "123456789"
PLAYER = {"name": "Fixture", "rosterUnit": [{"definitionId": key + ":SEVEN_STAR"} for key in UNITS]}


class UnitAliasParityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(database, "DB_NAME", str(Path(tmp) / "parity.db")))
        self.enterContext(patch.object(unit_aliases, "_state", dict(unit_aliases._state)))
        unit_aliases.invalidate()
        self.enterContext(patch.object(search, "_units_cache", (0.0, [])))
        self.enterContext(patch.object(core, "_sessions", {}))
        database.init_db()
        database.upsert_game_units(UNITS)

    async def test_discord_and_telegram_build_one_card_with_the_same_ordered_aliases(self):
        player_read = Mock(return_value=PLAYER)
        bot = SimpleNamespace(comlink=SimpleNamespace(get_player=player_read), stat_calc=object())
        cards = UnitForecastCog(bot)
        bot.get_cog = Mock(return_value=cards)
        discord = SimpleNamespace(
            author=SimpleNamespace(id=5), response=SimpleNamespace(defer=AsyncMock()),
            edit_original_response=AsyncMock(),
        )
        telegram = SimpleNamespace(
            args=", ".join(ALIASES) + " | " + ALLY_CODE, access={"guild_id": 1}, user={"id": 5},
            owner_id="5", app=bot, action=AsyncMock(), reply=AsyncMock(), reply_photo=AsyncMock(),
        )
        with (
            patch("cogs.unit_test.guild_resolver.resolve_guild_id", return_value=1),
            patch("cogs.unit_test.stat_engine.wait_stat_calc", new=AsyncMock(return_value=True)),
            patch.object(more, "_stat_calc", new=AsyncMock(return_value=bot.stat_calc)),
            patch.object(toon, "build", return_value="card rows") as build,
            patch.object(toon_image, "render", return_value=b"fixture png") as render,
        ):
            options = []
            for alias, unit in zip(ALIASES, UNITS, strict=True):
                choices = await autocomplete_character_unit(discord, alias)
                self.assertTrue(choices, alias)
                self.assertTrue(choices[0].value.endswith(f"[{unit}]"), alias)
                options.append(choices[0].value)
            await UnitTestCog.unit_test_cmd.callback(
                UnitTestCog(bot), discord, options[0], аликод=ALLY_CODE,
                юнит2=options[1], юнит3=options[2], юнит4=options[3], юнит5=options[4],
                участник=None, сравнение=False, звёзды=None, гир=None, релик=None, альт=False,
                обновить=False,
            )
            discord.response.defer.assert_awaited_once_with(ephemeral=False)
            discord.edit_original_response.assert_awaited_once()
            self.assertEqual(discord.edit_original_response.await_args.kwargs["file"].filename, "toon.png")
            player_read.assert_called_once_with(allycode=ALLY_CODE)
            build.assert_called_once_with(bot.stat_calc, [PLAYER], list(UNITS))
            render.assert_called_once_with("card rows")

            player_read.reset_mock()
            build.reset_mock()
            render.reset_mock()
            await more.cmd_unit(telegram)
            telegram.reply.assert_not_awaited()
            telegram.reply_photo.assert_awaited_once()
            self.assertEqual(telegram.reply_photo.await_args.args[:2], (b"fixture png", "toon.png"))
            player_read.assert_called_once_with(allycode=ALLY_CODE)
            build.assert_called_once_with(bot.stat_calc, [PLAYER], list(UNITS))
            render.assert_called_once_with("card rows")

    def test_web_squad_form_persists_the_same_ordered_aliases(self):
        app = FastAPI()
        app.include_router(tb_squads.router, prefix="/tb/squads")
        app.dependency_overrides[tb_squads.require_officer_access] = lambda: {"guild_id": 1, "discord_id": "5"}
        with TestClient(app) as client:
            response = client.post(
                "/tb/squads/add",
                data={"planet": "fixture-planet", "mission": "fixture-mission", "name": "Alias squad",
                      "phase": "1", "units": ", ".join(ALIASES)},
                follow_redirects=False,
            )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/tb/squads?phase=1#fixture-planet")
        rows = squads_store.overrides(1)[("fixture-planet", "fixture-mission")]["custom"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["units"], list(UNITS))
