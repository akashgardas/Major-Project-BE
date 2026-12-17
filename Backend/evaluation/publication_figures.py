"""Render labeled, standalone vector figures using the standard library."""
from html import escape

INK = "#172332"
SECONDARY = "#485767"
GRID = "#ccd4de"
BLUE = "#16628a"
ORANGE = "#a94217"


class Figure:
    def __init__(self, width, height, title, description):
        self.parts = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" '
            'role="img" aria-labelledby="figure-title figure-description">',
            f'<title id="figure-title">{escape(title)}</title>',
            f'<desc id="figure-description">{escape(description)}</desc>',
            f'<rect width="{width}" height="{height}" fill="#fff"/>',
            '<g font-family="Arial, Helvetica, sans-serif">',
        ]
        self.text(24, 32, title, size=21, weight=700)
        self.text(24, 56, description, size=13, color=SECONDARY)

    def text(self, x, y, value, *, size=14, weight=400, color=INK, anchor="start"):
        self.parts.append(
            f'<text x="{x}" y="{y}" font-size="{size}" font-weight="{weight}" fill="{color}" '
            f'text-anchor="{anchor}">{escape(str(value))}</text>'
        )

    def line(self, x1, y1, x2, y2, *, color=GRID, width=1):
        self.parts.append(
            f'<line x1="{x1:.2f}" y1="{y1:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" stroke="{color}" stroke-width="{width}"/>'
        )

    def marker(self, x, y, *, square=False, color=BLUE):
        if square:
            self.parts.append(f'<rect x="{x - 4:.2f}" y="{y - 4:.2f}" width="8" height="8" fill="{color}"/>')
        else:
            self.parts.append(f'<circle cx="{x:.2f}" cy="{y:.2f}" r="4.6" fill="{color}"/>')

    def axis(self, left, right, top, bottom, maximum, ticks, label):
        def position(value):
            return left + (right - left) * value / maximum

        for tick in ticks:
            x = position(tick)
            self.line(x, top, x, bottom)
            self.text(x, bottom + 19, str(tick), size=12, anchor="middle")
        self.line(left, bottom, right, bottom, color=INK)
        self.text((left + right) / 2, bottom + 41, label, size=13, anchor="middle")
        return position

    def save(self, path):
        path.write_text("\n".join([*self.parts, "</g>", "</svg>", ""]), encoding="utf-8")


def overhead(path, data):
    figure = Figure(700, 248, "A. Local Rosetta processing overhead",
                    "Phase 9C · 700 paired timings per adapter · mocked provider transports")
    stats = {r["provider"]: r["paired_overhead_latency_ms"] for r in data
             if r["experiment"] == "provider_processing" and r["arm"] == "rosetta"}
    axis = figure.axis(124, 615, 82, 183, 1, (0, 0.25, 0.5, 0.75, 1), "Paired Rosetta minus direct time (ms)")
    for provider, y in (("gemini", 108), ("groq", 150)):
        result = stats[provider]
        figure.text(24, y + 5, provider.title(), weight=700)
        for label, square, color in (("median", False, BLUE), ("p95", True, ORANGE)):
            value = result[label]
            x = axis(value)
            figure.marker(x, y, square=square, color=color)
            figure.text(x + 9, y + 5, f"{value:.3f}", size=12, color=color)
    figure.marker(475, 238, color=BLUE)
    figure.text(486, 242, "Median", size=12)
    figure.marker(550, 238, square=True, color=ORANGE)
    figure.text(561, 242, "P95", size=12)
    figure.save(path)


def retrieval(path, data):
    figure = Figure(700, 300, "B. Semantic and hybrid retrieval tied",
                    "Phase 9C · macro-averages over six labeled queries and 12 synthetic passages")
    axis = figure.axis(213, 608, 84, 236, 1, (0, 0.25, 0.5, 0.75, 1), "Score (0–1)")
    stats = {r["arm"]: r for r in data if r["experiment"] == "retrieval"}
    for index, (metric, label) in enumerate((("precision", "Precision@2"), ("recall", "Recall@2"))):
        base = 111 + 72 * index
        figure.text(24, base + 15, label, weight=700)
        for name, y, square, color in (("semantic", base, False, BLUE), ("hybrid", base + 23, True, ORANGE)):
            figure.text(124, y + 4, name.title(), size=13)
            value = stats[name][metric]
            x = axis(value)
            figure.line(axis(0), y, x, y, color=color, width=2)
            figure.marker(x, y, square=square, color=color)
            figure.text(x + 10, y + 4, f"{value:.3f}", size=12, color=color)
    figure.save(path)


def live_pairs(path, data):
    figure = Figure(900, 370, "C. Latest live run: matched latency and token usage",
                    "Phase 9D.1 · five successful pairs · the initial partial run is excluded")
    figure.marker(688, 80, color=BLUE)
    figure.text(699, 84, "Gemini", size=13)
    figure.marker(772, 80, square=True, color=ORANGE)
    figure.text(783, 84, "Groq", size=13)
    latency_axis = figure.axis(172, 490, 99, 287, 3000, (0, 750, 1500, 2250, 3000), "End-to-end latency (ms)")
    token_axis = figure.axis(560, 862, 99, 287, 3000, (0, 750, 1500, 2250, 3000), "Reported total tokens")
    labels = {
        "explain-fractions": "Fractions explanation", "explain-binary": "Binary explanation",
        "mcq-area": "Area MCQ", "mcq-energy": "Energy MCQ", "roadmap-statistics": "Statistics roadmap",
    }
    for index, row in enumerate(data):
        y = 118 + 34 * index
        figure.text(24, y + 4, labels.get(row["case"], row["case"]), size=13)
        for metric, axis in (("latency_ms", latency_axis), ("total_tokens", token_axis)):
            first, second = (row[p][metric] for p in ("gemini", "groq"))
            if first is None or second is None:
                continue
            x1, x2 = axis(first), axis(second)
            figure.line(x1, y - 3, x2, y + 3, color=SECONDARY)
            figure.marker(x1, y - 3, color=BLUE)
            figure.marker(x2, y + 3, square=True, color=ORANGE)
    figure.text(24, 352, "Each line joins two responses to the same fixture. Token accounting follows each provider’s report.",
                size=12, color=SECONDARY)
    figure.save(path)


def write_figures(output, data):
    offline = data["offline"]["metrics"]
    overhead(output / "fig1_rosetta_overhead.svg", offline)
    retrieval(output / "fig2_retrieval_tie.svg", offline)
    live_pairs(output / "fig3_live_pairs.svg", data["live_runs"]["latest"]["paired_cases"])
