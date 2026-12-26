"""Fork: on a phone the menu button is the first thing in the top bar, left of the logo."""
import pathlib

BASE = (pathlib.Path(__file__).parent.parent / "web" / "templates" / "base.html").read_text(encoding="utf-8")


def test_the_menu_button_comes_before_the_logo():
    header = BASE[BASE.index("<!-- Mobile Header -->"):BASE.index("<!-- Sidebar Overlay -->")]
    assert header.count('id="mobile-menu-btn"') == 1
    assert header.index('id="mobile-menu-btn"') < header.index("static/mate-icon.svg") < header.index("api/refresh")
