"""Fork: the add-ons' pages turn over with the theme like the rest: every text on them can be read."""
import pytest

pytest.importorskip("fastapi", reason="web/main.py needs fastapi (absent in the minimal CI env)")
pytest.importorskip("uvicorn", reason="the page has to be SERVED, not rendered in-process")
sync_api = pytest.importorskip("playwright.sync_api",
                               reason="needs playwright + `playwright install chromium`")

from test_the_page_wears_the_theme_the_reader_chose_in_a_browser import (  # noqa: E402,F401
    SHOWN, UNREADABLE, _chromium, _page, browser)
from web_in_a_browser import CHARGE_SQL, TRIP_SQL, seed_database, served  # noqa: E402


@pytest.fixture(scope="module")
def mate(tmp_path_factory):
    data = tmp_path_factory.mktemp("mate-add-ons-theme")
    db = data / ("leapmotor_mate" + ".db")
    on = "INSERT OR REPLACE INTO settings (key, value) VALUES (?, '1')"
    seed_database(db, "LVIN0000000000001", [
        *[(on, ("addon_" + a,)) for a in ("meter", "tariffs", "smart_charging", "charger", "climate", "briefing")],
        (on, ("ice_compare_enabled",)),
        (CHARGE_SQL, (1, "2026-07-03T08:00:00+00:00", "2026-07-03T09:00:00+00:00")),
        ("UPDATE charges SET location_type = 'HOME', cost = 2.5", ()),
        (TRIP_SQL, (1, "2026-07-02T08:00:00+00:00", "2026-07-02T08:30:00+00:00"))])
    with served(data, db) as url:
        yield url


@pytest.mark.parametrize("theme", ["dark", "light"])
@pytest.mark.parametrize("path", ["/", "/charges", "/meter", "/climate", "/settings", "/statistics/ice"])
def test_every_text_of_the_add_ons_can_be_read(mate, browser, theme, path):
    page = _page(browser, chosen=theme)
    assert page.goto(mate + path).status == 200
    assert page.url.split("?")[0] == mate + path, "sent to another page"
    page.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
    page.wait_for_timeout(400)
    assert page.evaluate(SHOWN) == theme
    assert page.evaluate(UNREADABLE) == []


def test_the_add_ons_are_in_the_menu(mate, browser):
    page = _page(browser)
    page.goto(mate + "/")
    for href in ("meter", "climate"):
        assert page.locator(f".nav-link[href={href}] svg").count() == 1
