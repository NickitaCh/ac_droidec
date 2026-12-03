"""Optional offline browser smoke for the real TB squad form. Requires local Playwright and Chrome."""
import json
from pathlib import Path
import sys
import tempfile
from urllib.parse import urlsplit
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi import FastAPI
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

import database
from services import tb_squads as squads_store, unit_aliases
from tests.test_unit_alias_parity import ALIASES, UNITS
from web.routes import tb_squads

ORIGIN = "http://droidec-fixture.test"
PLANET, MISSION = "Coruscant", "fixture-mission"


def browser_check(client):
    def forward(route):
        request = route.request
        url = urlsplit(request.url)
        if url.scheme != "http" or url.netloc != "droidec-fixture.test" or url.path not in {
            "/tb/squads", "/tb/squads/add",
        }:
            route.abort()
            return
        response = client.request(request.method, url.path + ("?" + url.query if url.query else ""),
                                  content=request.post_data_buffer, headers=request.headers,
                                  follow_redirects=False)
        headers = {key: value for key, value in response.headers.items() if key != "content-length"}
        route.fulfill(status=response.status_code, headers=headers, body=response.content)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome", headless=True, args=["--host-resolver-rules=MAP * ~NOTFOUND"])
        try:
            context = browser.new_context(service_workers="block")
            context.route("**/*", forward)
            page = context.new_page()
            page.goto(ORIGIN + "/tb/squads")
            form = page.locator("form[action='/tb/squads/add']")
            form.locator("input[name='name']").fill("Alias browser smoke")
            form.locator("input[name='units']").fill(", ".join(ALIASES))
            with page.expect_response(lambda response: response.request.method == "POST") as posted:
                form.locator("button[type='submit']").click()
            assert posted.value.status == 303, posted.value.status
            expect(page.get_by_text("Alias browser smoke", exact=True)).to_be_visible()
            images = page.locator(".tbsq-list li img").evaluate_all(
                "(images) => images.map(image => image.getAttribute('src'))"
            )
            assert images == [f"/unit-img/{unit}" for unit in UNITS], images
        finally:
            browser.close()


def main():
    app = FastAPI()
    app.include_router(tb_squads.router, prefix="/tb/squads")
    app.dependency_overrides[tb_squads.require_officer_access] = lambda: {
        "guild_id": 1, "discord_id": "5", "username": "Fixture", "tier": "officer", "bot_profile": "test",
    }
    with (tempfile.TemporaryDirectory() as tmp,
          patch.object(database, "DB_NAME", str(Path(tmp) / "parity.db")),
          patch.object(unit_aliases, "_state", dict(unit_aliases._state)),
          patch.object(tb_squads, "_rosters", {})):
        unit_aliases.invalidate()
        database.init_db()
        database.upsert_game_units(UNITS)
        database.set_bot_state(squads_store.BASE_KEY, json.dumps({"planets": {PLANET: {
            "phase": 1, "bonus": False, "missions": [
                {"id": MISSION, "label": "Fixture", "requirements": [], "squads": []},
            ],
        }}}), guild_id=0)
        with TestClient(app) as client:
            browser_check(client)
    print("Chrome squad form: five aliases resolved and displayed in order (offline fixture).")


if __name__ == "__main__":
    main()
