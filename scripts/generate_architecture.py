#!/usr/bin/env python3
"""İç `app.*` import ağacını bağımlılıksız SVG + DOT olarak üret.

Karşılaştırma/audit aracı olarak pydeps (https://github.com/thebjorn/pydeps)
seçildi. Bu betik aynı statik import fikrini CI'da Graphviz gerektirmeden,
depoya uygun ve deterministik bir görünüm halinde üretir.
"""

from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
SVG_PATH = ROOT / "architecture.svg"
DOT_PATH = ROOT / "architecture.dot"

LEGACY_PREFIXES = (
    "app.upstream",
    "app.services.recaptcha",
    "app.services.account",
    "app.services.keepalive",
    "app.services.slot_roles",
)
FLEET_PREFIXES = ("app.providers", "app.autopilot", "app.telegram")


def module_name(path: Path) -> str:
    rel = path.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def load_graph() -> tuple[list[str], set[tuple[str, str]]]:
    paths = sorted(APP.rglob("*.py"))
    modules = sorted({module_name(path) for path in paths})
    known = set(modules)
    edges: set[tuple[str, str]] = set()
    for path in paths:
        source = module_name(path)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.append(node.module)
            for imported in names:
                if not imported.startswith("app"):
                    continue
                target = imported
                while target not in known and "." in target:
                    target = target.rsplit(".", 1)[0]
                if target in known and target != source:
                    edges.add((source, target))
    return modules, edges


def group_of(module: str) -> str:
    parts = module.split(".")
    return parts[1] if len(parts) > 1 else "root"


def color_of(module: str) -> str:
    if module.startswith(LEGACY_PREFIXES):
        return "#fee2e2"
    if module.startswith(FLEET_PREFIXES):
        return "#dcfce7"
    return "#dbeafe"


def write_dot(modules: list[str], edges: set[tuple[str, str]]) -> None:
    lines = ["digraph apiwrapper {", "  rankdir=LR;", '  node [shape=box,fontname="Arial"];']
    for module in modules:
        lines.append(f'  "{module}";')
    for source, target in sorted(edges):
        lines.append(f'  "{source}" -> "{target}";')
    lines.append("}")
    DOT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_svg(modules: list[str], edges: set[tuple[str, str]]) -> None:
    grouped: dict[str, list[str]] = defaultdict(list)
    for module in modules:
        grouped[group_of(module)].append(module)
    groups = sorted(grouped, key=lambda name: (name == "root", name))
    col_width, row_height, box_w, box_h = 310, 34, 286, 25
    top = 105
    max_rows = max(len(grouped[name]) for name in groups)
    width = max(1280, 30 + len(groups) * col_width)
    height = top + max_rows * row_height + 70
    positions: dict[str, tuple[float, float]] = {}
    for col, group in enumerate(groups):
        x = 22 + col * col_width
        for row, module in enumerate(sorted(grouped[group])):
            positions[module] = (x, top + row * row_height)

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">',
        "<style>text{font-family:Arial,sans-serif}.node{stroke:#334155;stroke-width:.8}"
        ".edge{stroke:#64748b;stroke-width:.45;opacity:.18}.title{font-size:22px;font-weight:700}"
        ".group{font-size:15px;font-weight:700}.label{font-size:10px}</style>",
        '<rect width="100%" height="100%" fill="#f8fafc"/>',
        '<text x="22" y="30" class="title">ApiWrapper iç bağımlılık ağacı</text>',
        f'<text x="22" y="52" font-size="12">{len(modules)} modül · {len(edges)} iç import '
        "· yeşil: ücretsiz filo/Agent · kırmızı: devre dışı hedef-site mirası · mavi: ortak</text>",
        '<rect x="22" y="65" width="14" height="14" fill="#dcfce7" stroke="#334155"/>'
        '<text x="42" y="76" font-size="11">aktif filo</text>',
        '<rect x="130" y="65" width="14" height="14" fill="#fee2e2" stroke="#334155"/>'
        '<text x="150" y="76" font-size="11">runtime dışı hedef mirası</text>',
        '<rect x="320" y="65" width="14" height="14" fill="#dbeafe" stroke="#334155"/>'
        '<text x="340" y="76" font-size="11">ortak altyapı</text>',
    ]
    for source, target in sorted(edges):
        x1, y1 = positions[source]
        x2, y2 = positions[target]
        out.append(
            f'<line class="edge" x1="{x1 + box_w}" y1="{y1 + box_h / 2}" '
            f'x2="{x2}" y2="{y2 + box_h / 2}"/>'
        )
    for col, group in enumerate(groups):
        x = 22 + col * col_width
        out.append(f'<text x="{x}" y="98" class="group">{escape(group)}</text>')
        for module in sorted(grouped[group]):
            nx, ny = positions[module]
            label = module.removeprefix("app.")
            out.append(
                f'<g><title>{escape(module)}</title><rect class="node" x="{nx}" y="{ny}" '
                f'width="{box_w}" height="{box_h}" rx="4" fill="{color_of(module)}"/>'
                f'<text class="label" x="{nx + 7}" y="{ny + 17}">{escape(label)}</text></g>'
            )
    out.append("</svg>")
    SVG_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


def main() -> None:
    modules, edges = load_graph()
    write_dot(modules, edges)
    write_svg(modules, edges)
    print(f"{SVG_PATH.name}: {len(modules)} modül, {len(edges)} bağlantı")


if __name__ == "__main__":
    main()
