"""One stylesheet and page shell for all dashboard reports (light and dark, no JavaScript)."""

from __future__ import annotations

from html import escape

CSS = """
:root { --bg:#f6f7f9; --card:#fff; --text:#1f2933; --muted:#6b7785; --line:#e3e7ec; --link:#1d6fd8;
  --ok:#198754; --warn:#b45309; --bad:#c62828; --run:#1d6fd8; --head:#212529; --headtext:#fff; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#16181b; --card:#212429; --text:#e6e9ed; --muted:#9aa5b1; --line:#333940; --link:#6aa8ff;
    --ok:#3fb27f; --warn:#e0a03a; --bad:#ef6a6a; --run:#6aa8ff; --head:#2b3036; --headtext:#e6e9ed; }
}
*, *::before, *::after { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--text); font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif; }
main { max-width:1280px; margin:0 auto; padding:1.25rem 1.5rem 3rem; }
a { color:var(--link); text-decoration:none; } a:hover { text-decoration:underline; }
h1 { font-size:1.5rem; margin:0 0 .25rem; } .sub { color:var(--muted); font-size:.85rem; margin-bottom:1rem; }
.grid { display:grid; gap:1rem; grid-template-columns:repeat(auto-fit,minmax(360px,1fr)); margin-bottom:1rem; }
.card { background:var(--card); border:1px solid var(--line); border-radius:.6rem; padding:1rem 1.25rem; margin-bottom:1rem; overflow-x:auto; }
.grid .card { margin-bottom:0; }
.card h2 { font-size:.75rem; letter-spacing:.08em; text-transform:uppercase; color:var(--muted); margin:0 0 .75rem; display:flex; justify-content:space-between; }
.tiles { display:grid; gap:.75rem; grid-template-columns:repeat(auto-fit,minmax(120px,1fr)); margin-bottom:1rem; }
.tile { background:var(--card); border:1px solid var(--line); border-radius:.6rem; padding:.7rem .9rem; }
.tile b { display:block; font-size:1.5rem; line-height:1.2; } .tile span { color:var(--muted); font-size:.75rem; text-transform:uppercase; letter-spacing:.05em; }
table { width:100%; border-collapse:collapse; font-size:.85rem; }
th { text-align:left; background:var(--head); color:var(--headtext); padding:.4rem .6rem; font-weight:600; white-space:nowrap; }
td { padding:.4rem .6rem; border-bottom:1px solid var(--line); vertical-align:middle; }
td.num, th.num { text-align:center; }
.muted { color:var(--muted); }
.pill { display:inline-block; padding:0 .45rem; border-radius:.7rem; font-size:.7rem; font-weight:600; border:1px solid currentColor; }
.pill-p1,.pill-vuln,.pill-bad { color:var(--bad); } .pill-cfd,.pill-warn { color:var(--warn); }
.pill-ok { color:var(--ok); } .pill-neutral { color:var(--muted); }
.overdue { color:var(--bad); font-weight:600; } .soon { color:var(--warn); font-weight:600; } .ontrack { color:var(--muted); }
.stage { display:inline-block; width:1.1rem; height:1.1rem; border-radius:50%; border:2px solid var(--line); background:var(--card); vertical-align:middle; }
td.track { padding:0; text-align:center; background:linear-gradient(var(--line),var(--line)) center/100% 2px no-repeat; }
td.track-done { background-image:linear-gradient(var(--ok),var(--ok)); }
.stage-done { background:var(--ok); border-color:var(--ok); }
.stage-current { border-color:var(--run); background:var(--run); box-shadow:0 0 0 3px color-mix(in srgb, var(--run) 25%, transparent); }
.stage-blocked { border-color:var(--bad); background:var(--bad); }
.dot { display:inline-block; width:.7rem; height:.7rem; border-radius:50%; margin-right:.2rem; background:var(--line); }
.dot-ok { background:var(--ok); } .dot-bad { background:var(--bad); } .dot-run { background:var(--run); } .dot-unknown { background:var(--muted); opacity:.4; }
.heat { text-align:center; min-width:2.5rem; } .heat-0 { color:var(--muted); }
.heat-1 { background:color-mix(in srgb, var(--ok) 15%, transparent); } .heat-2 { background:color-mix(in srgb, var(--ok) 30%, transparent); }
.heat-3 { background:color-mix(in srgb, var(--ok) 50%, transparent); } .heat-4 { background:color-mix(in srgb, var(--ok) 70%, transparent); }
.feed { list-style:none; margin:0; padding:0; } .feed li { padding:.35rem 0; border-bottom:1px solid var(--line); display:flex; gap:.6rem; }
.feed .when { color:var(--muted); min-width:3rem; font-size:.8rem; }
.tone-success .who { color:var(--ok); } .tone-warning .who { color:var(--warn); } .tone-error .who { color:var(--bad); }
h2 { font-size:1.25rem; margin:1.6rem 0 .6rem; padding-bottom:.25rem; border-bottom:1px solid var(--line); }
h3 { font-size:1.05rem; margin:1.3rem 0 .4rem; } h4, h5, h6 { margin:1rem 0 .4rem; }
p { margin:.4rem 0 .75rem; } ul, ol { padding-left:1.5rem; margin:.4rem 0 .75rem; } li { margin-bottom:.2rem; }
hr { border:0; border-top:1px solid var(--line); margin:1.25rem 0; }
code { background:var(--bg); padding:.1rem .35rem; border-radius:.25rem; font-size:.85em; font-family:"SFMono-Regular",Consolas,Menlo,monospace; }
pre { background:var(--bg); border:1px solid var(--line); border-radius:.4rem; padding:.8rem 1rem; overflow-x:auto; } pre code { background:none; padding:0; }
blockquote { margin:.6rem 0; padding:.1rem .9rem; border-left:4px solid var(--line); color:var(--muted); }
img { max-width:100%; height:auto; border-radius:.375rem; margin:.5rem 0; }
td { overflow-wrap: anywhere; word-break: break-word; }
.risk-high { border-left:4px solid var(--bad); padding-left:.75rem; margin-bottom:.75rem; }
.risk-med { border-left:4px solid var(--warn); padding-left:.75rem; margin-bottom:.75rem; }
.risk-low { border-left:4px solid var(--run); padding-left:.75rem; margin-bottom:.75rem; }
.cell-ok { background:var(--ok); } .cell-warn { background:#d4a017; } .cell-danger { background:#e3822a; } .cell-bad { background:var(--bad); }
.cell-ok, .cell-warn, .cell-danger, .cell-bad { color:#fff; text-align:center; cursor:help; }
.cell-here { outline:3px solid var(--run); outline-offset:-3px; }
.legend { display:flex; gap:1rem; flex-wrap:wrap; margin:.75rem 0; } .legend span { display:flex; align-items:center; gap:.4rem; }
.legend i { width:1.1rem; height:1.1rem; border-radius:3px; display:inline-block; }
"""


def document(title: str, body: str) -> str:
    """The page shell around ``body`` (already-safe HTML, e.g. converted markdown); ``title`` is escaped."""
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{escape(title)}</title><style>{CSS}</style></head>"
        f"<body><main>{body}</main></body></html>"
    )


def page(title: str, body: str, subtitle: str = "") -> str:
    """A dashboard page: ``document`` with the title as heading and an escaped subtitle line."""
    sub = f'<div class="sub">{escape(subtitle)}</div>' if subtitle else ""
    return document(title, f"<h1>{escape(title)}</h1>{sub}{body}")
