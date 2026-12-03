import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tg_bot import more
from tg_bot.core import CALLBACKS


class TelegramUnitSquadTests(unittest.IsolatedAsyncioTestCase):
    def context(self, text):
        return SimpleNamespace(
            args=text, access={"guild_id": 1}, user={"id": 5}, reply=AsyncMock(), action=AsyncMock(),
            reply_photo=AsyncMock(), edit=AsyncMock(),
        )

    async def test_list_renders_five_characters_with_one_player_read_and_one_photo(self):
        ctx = self.context("Рей, Бен Соло, Люк, Оби-Ван, Йода | 123456789")
        base_ids = ["REY", "BEN", "LUKE", "KENOBI", "YODA"]
        players = [{"name": "Игрок", "rosterUnit": [{"definitionId": "REY"}]}]
        searches = Mock(side_effect=[[(base_id, name)] for base_id, name in zip(
            base_ids, ["Рей", "Бен Соло", "Люк", "Оби-Ван", "Йода"])])
        with (
            patch.object(more, "_unit_matches", searches),
            patch.object(more.database, "get_unit_types", return_value={}),
            patch.object(more, "_targets", new=AsyncMock(return_value=["123456789"])) as targets,
            patch.object(more, "_stat_calc", new=AsyncMock(return_value="calc")),
            patch.object(more, "_card_players", new=AsyncMock(return_value=(players, [None]))) as read,
            patch.object(more.toon, "build", return_value="rows") as build,
            patch.object(more.toon_image, "render", return_value=b"png") as render,
            patch.object(more, "_own_ally_code", return_value=None),
        ):
            await more.cmd_unit(ctx)
        self.assertEqual(targets.await_args.args[2], "123456789")
        read.assert_awaited_once_with(ctx, ["123456789"], 1, False)
        build.assert_called_once_with("calc", players, base_ids)
        render.assert_called_once_with("rows")
        ctx.reply_photo.assert_awaited_once()
        self.assertEqual(ctx.reply_photo.await_args.args[:2], (b"png", "toon.png"))

    async def test_ambiguous_second_character_keeps_the_first(self):
        ctx = self.context("Бен Соло, Люк | 123456789")
        with (
            patch.object(more, "_unit_matches", side_effect=[
                [("BEN", "Бен Соло")], [("LUKE", "Люк"), ("JKL", "Рыцарь-джедай Люк")],
            ]),
            patch.object(more.database, "get_game_unit_name", return_value="Люк"),
            patch.object(more.database, "get_unit_types", return_value={}),
            patch.object(more, "_targets", new=AsyncMock(return_value=["123456789"])),
            patch.object(more, "_stat_calc", new=AsyncMock(return_value="calc")),
            patch.object(more, "_card_players", new=AsyncMock(return_value=([{"rosterUnit": ["unit"]}], [None]))),
            patch.object(more.toon, "build") as build,
            patch.object(more.toon_image, "render", return_value=b"png"),
            patch.object(more, "_own_ally_code", return_value=None),
        ):
            await more.cmd_unit(ctx)
            build.assert_not_called()
            callback = ctx.reply.await_args.kwargs["keyboard"][0][0]["callback_data"]
            prefix, payload = callback.split("|", 1)
            self.assertLessEqual(len(callback.encode()), 64)
            await CALLBACKS[prefix].handler(ctx, payload)
            await CALLBACKS[prefix].handler(ctx, payload)
        self.assertEqual(build.call_args.args[2], ["BEN", "LUKE"])
        ctx.reply_photo.assert_awaited_once()

    async def test_rejects_more_than_five_before_search(self):
        ctx = self.context("А, Б, В, Г, Д, Е")
        with patch.object(more, "_unit_matches") as search:
            await more.cmd_unit(ctx)
        search.assert_not_called()
        self.assertIn("5", ctx.reply.await_args.args[0])
