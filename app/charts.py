"""Kleine Bausteine für Diagramme (Ringe): reine Rechnung, das Zeichnen übernimmt das Template `_charts.html`."""

import math

RADIUS = 40
CIRCUMFERENCE = 2 * math.pi * RADIUS  # Umfang des Rings im 100×100-Bild
COLORS = ["var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)"]  # Palettenplätze, mehr als 4 Teile werden zu „Weitere“
OTHER_COLOR = "var(--muted)"


def ring_dash(percent) -> float:
    """Länge des gefüllten Bogens für 0–100 %. Alles außerhalb wird begrenzt, Unsinn (None, Text) ergibt 0."""
    try:
        pct = float(percent)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(pct):
        return 0.0
    return round(CIRCUMFERENCE * min(max(pct, 0.0), 100.0) / 100, 1)


def donut_segments(items: list[tuple[str, float]], max_parts: int = 4) -> list[dict]:
    """[(Name, Wert), …] -> Teile mit Farbe, Bogenlänge und Anteil. Größte zuerst; Rest wird „Weitere“.

    Ein Kreisdiagramm taugt nur für wenige Teile: ab dem fünften Teil wird zusammengefasst.
    Teile ohne Wert (0 oder negativ) werden weggelassen.
    """
    parts = sorted(((n, float(v)) for n, v in items if v and float(v) > 0), key=lambda p: -p[1])
    merged = len(parts) > max_parts
    if merged:
        rest = sum(v for _, v in parts[max_parts - 1:])
        parts = parts[: max_parts - 1] + [("Weitere", rest)]
    total = sum(v for _, v in parts)
    if not total:
        return []
    out, start = [], 0.0
    for index, (name, value) in enumerate(parts):
        length = CIRCUMFERENCE * value / total
        is_other = merged and index == len(parts) - 1
        out.append({
            "name": name,
            "value": value,
            "percent": round(value * 100 / total),
            "dash": round(length, 1),
            "offset": round(-start, 1),
            "color": OTHER_COLOR if is_other else COLORS[index % len(COLORS)],
        })
        start += length
    return out
