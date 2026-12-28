"""
servishub.web.dashboard
=======================
Ugrađeni Modern Enterprise Dark-Mode Web Dashboard (HTML5, CSS3, Vanilla JS, SSE).
Implementira Linear/Vercel estetiku, Collapsible Sidebar, Hibridni Cockpit sa 1 Hz ogledalom ekrana
i Zero-Dependency arhitekturu usklađenu sa Google Stitch DESIGN.md i PRD/RFC specifikacijama.

HTML, CSS i JS izvori nalaze se odvojeno u ``servishub/web/static/`` radi čitljivosti,
lintovanja i direktnog serviranja, a ``HTML_DASHBOARD`` ih spaja bez spoljnih zavisnosti.
"""

import os
from servishub.version import VERSION

_STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

_MODULAR_CSS_FILES = (
    os.path.join("css", "tokens.css"),
    os.path.join("css", "layout.css"),
    os.path.join("css", "components.css"),
)

_MODULAR_JS_FILES = (
    os.path.join("js", "core.js"),
    os.path.join("js", "fleet.js"),
    os.path.join("js", "cockpit.js"),
    os.path.join("js", "records.js"),
    os.path.join("js", "drivers.js"),
    os.path.join("js", "updates.js"),
    os.path.join("js", "wis_media.js"),
    os.path.join("js", "analytics.js"),
    os.path.join("js", "users.js"),
    os.path.join("js", "app.js"),
)


def build_dashboard_html() -> str:
    """
    Sastavlja ugrađeni HTML dashboard bez eksternih zavisnosti,
    spajajući modularne CSS i JS izvore u tačnom redosledu.
    """
    index_path = os.path.join(_STATIC_DIR, "index.html")
    with open(index_path, "r", encoding="utf-8") as f:
        html_tpl = f.read()

    css_chunks = []
    for rel in _MODULAR_CSS_FILES:
        fp = os.path.join(_STATIC_DIR, rel)
        if os.path.isfile(fp):
            with open(fp, "r", encoding="utf-8") as cf:
                css_chunks.append(cf.read())
    css_src = "\n\n".join(css_chunks)

    js_chunks = []
    for rel in _MODULAR_JS_FILES:
        fp = os.path.join(_STATIC_DIR, rel)
        if os.path.isfile(fp):
            with open(fp, "r", encoding="utf-8") as jf:
                js_chunks.append(jf.read())
    js_src = "\n\n".join(js_chunks)

    html = html_tpl.replace("<!-- __DASHBOARD_CSS__ -->", f"<style>\n{css_src}\n    </style>")
    html = html.replace("<!-- __DASHBOARD_JS__ -->", f"<script>\n{js_src}\n    </script>")
    return html.replace("__WIS_VERSION__", VERSION)


def _load_dashboard_html() -> str:
    return build_dashboard_html()


HTML_DASHBOARD = build_dashboard_html()
