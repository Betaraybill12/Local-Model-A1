"""Static checks on index.html that keep the interface's promises from quietly regressing.

They read the page source, so they cannot judge how it looks. The browser checks (tile grid, floating player)
were run by hand against a real server; these tests pin the wiring that those checks found broken once.
"""
import re
from pathlib import Path

import pytest

PAGE = (Path(__file__).resolve().parent.parent / 'index.html').read_text(encoding='utf-8')
STYLE = PAGE[PAGE.index('<style>'):PAGE.index('</style>')]
BODY = PAGE[PAGE.index('</style>'):]
SCRIPT = BODY[BODY.index('<script>'):BODY.rindex('</script>')]


def css_rule(selector):
    match = re.search(r'(?m)^' + re.escape(selector) + r'\s*\{(.*?)\n?\}', STYLE, re.S)
    assert match, f'no CSS rule for {selector}'
    return match[1]


def test_no_bubble_design_is_left():
    assert not re.search(r'bubble|jelly', PAGE, re.I)
    animated = re.findall(r'animation:\s*([\w-]+)', STYLE)
    assert not {'drift', 'float', 'jelly-sway'} & set(animated)               # the backdrop no longer moves
    assert 'border-radius: 50%' not in css_rule('.cover')


def test_tiles_are_six_across_and_taller_than_wide():
    assert '--cols: 6;' in STYLE
    assert 'grid-template-columns: repeat(var(--cols), minmax(0, 1fr))' in css_rule('.tiles')
    assert 'aspect-ratio: 2 / 3' in css_rule('.tile')                          # portrait
    for narrower in ('--cols: 4', '--cols: 3', '--cols: 2'):                   # fewer, never more, as room shrinks
        assert narrower in STYLE


def test_the_glass_is_translucent_and_has_fallbacks():
    assert 'backdrop-filter' in css_rule('.glass, .rail, .settings-card, dialog')
    assert 'prefers-reduced-transparency' in STYLE and 'prefers-reduced-motion' in STYLE
    assert re.search(r'--glass:\s*linear-gradient\(150deg, rgb\(255 255 255 / \.\d+\)', STYLE)


def test_the_player_is_a_floating_window_not_a_modal():
    assert 'showModal' not in re.sub(r"get\('(preview|unlock|site-check)'\)\.showModal\(\)|dialog\.showModal\(\)|swipeDialog\.showModal\(\)", '', SCRIPT)
    assert 'playerBox.show()' in SCRIPT
    assert 'position: fixed' in css_rule('#player')
    # a floating player must not count as a modal dialog for the polling and "/" shortcut guards
    assert SCRIPT.count("dialog[open]:not(#player)") >= 2 and "document.querySelector('dialog[open]')" not in SCRIPT
    for needed in ('expand-player', 'player-grip', 'player-bar', "event.key !== 'Escape'", 'playerBox.contains(document.activeElement)'):
        assert needed in PAGE


def test_every_navigation_item_has_a_view_and_the_search_shortcut_goes_to_the_library():
    views = re.findall(r'<button type="button" data-view="(\w+)"', PAGE)
    assert views == ['home', 'all', 'swipe', 'explore', 'search', 'settings']
    handled = {'home': "get('home-view')", 'all': "get('library-view')", 'explore': "get('explore-view')", 'settings': "get('settings-view')",
               'swipe': 'openSwipe().catch(showError)'}
    for view, marker in handled.items():
        assert marker in SCRIPT, view
    search = re.search(r"if \(next === 'search'\) \{.*?\n  \}", SCRIPT, re.S)[0]
    assert "setView('all')" in search and "get('query').focus()" in search     # it once navigated Home by mistake
    assert "setView('search')" in SCRIPT                                         # the round search button


def test_category_tiles_point_at_real_sections():
    targets = re.findall(r'data-go="([\w-]+)"', PAGE)
    assert targets == ['local-section', 'audio-section', 'source-section', 'explore']
    for target in targets:
        if target != 'explore':
            assert f'id="{target}"' in PAGE


def test_every_icon_reference_exists():
    symbols = set(re.findall(r'<symbol id="([\w-]+)"', PAGE))
    used = set(re.findall(r'<use (?:id="[\w-]+" )?href="#([\w-]+)"', PAGE)) | set(re.findall(r"'#(i-[\w-]+)'", PAGE))
    assert used and used <= symbols, used - symbols


def test_the_page_stays_within_its_content_security_policy():
    assert not re.search(r'\son(click|load|error|change|submit)\s*=', BODY.split('<script>')[0])    # no inline handlers in the markup
    external = set(re.findall(r'(?:src|href)="(https?://[^"]+)"', PAGE))
    assert not external, external                                               # everything the page loads is inline or same-origin
    assert '<link rel="icon" type="image/png" href="data:image/png;base64,' in PAGE
    assert PAGE.count('<script') == 1 and PAGE.count('<style') == 1                # the CSP hashes exactly these two blocks


def test_tile_colours_stay_in_the_blue_to_violet_family():
    assert re.search(r'return 200 \+ Array\.from\(title\)\.reduce\(.*% 110, 52\)', SCRIPT)


@pytest.mark.parametrize('name', ['splash-emblem', 'glyph'])
def test_the_emblem_is_used(name):
    assert name in PAGE
