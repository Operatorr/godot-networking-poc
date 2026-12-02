"""Render the article figure prototype with the reading edition's dependencies."""
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle
from matplotlib.ticker import NullLocator


HERE = Path(__file__).resolve().parent
THEMES = {
    "light": dict(paper="#ffffff", ink="#19264a", muted="#4d5e79", grid="#dfe6f0",
                  blue="#244ec5", teal="#067a83", amber="#8b5909", red="#ac3d28"),
    "dark": dict(paper="#172137", ink="#f2f6ff", muted="#b8c8e3", grid="#354560",
                 blue="#9bb7ff", teal="#69dfda", amber="#efc683", red="#ff9e87"),
}


def title(fig, eyebrow, heading, subtitle, left=.065):
    fig.text(left, .96, eyebrow, size=10, weight="bold", color=palette["blue"], va="top")
    fig.text(left, .905, heading, size=19, weight="bold", va="top")
    fig.text(left, .84, subtitle, size=10, color=palette["muted"], va="top")


def save(fig, name):
    fig.savefig(HERE / f"{name}-{theme}.png", dpi=200)
    plt.close(fig)


def egress(population, rate, cap):
    # C1 §2 / Appendix A. Round entity bits up independently in each datagram.
    header, overhead, payload_limit, record_bits = 12, 38, 1200, 63
    records_per_packet = (payload_limit - header) * 8 // record_bits
    visible = min(population - 1, cap)
    wire_bytes = sum(
        header + overhead + (min(records_per_packet, visible - start) * record_bits + 7) // 8
        for start in range(0, visible, records_per_packet)
    )
    return population * rate * wire_bytes * 8 / 1_000_000


def egress_plot(split=False):
    fig = plt.figure(figsize=(7.2, 4.65))
    title(fig, "F2  /  EGRESS MODEL", "Server egress vs. connected players",
          "63-bit player records over IPv4. Both axes use log scales.")
    populations = range(16, 1001)
    ticks = [16, 64, 200, 1000]
    if split:
        axes = fig.subplots(1, 2, sharey=True)
        fig.subplots_adjust(left=.12, right=.94, bottom=.19, top=.73, wspace=.17)
        groups = [(30,), (60,)]
    else:
        axes = [fig.add_axes((.135, .19, .80, .58))]
        groups = [(30, 60)]
        ticks = [16, 32, 64, 100, 200, 500, 1000]

    for ax, rates in zip(axes, groups):
        ax.set(xscale="log", yscale="log", xlim=(16, 1000), ylim=(.5, 6000))
        ax.set_xticks(ticks, [f"{n:,}" for n in ticks])
        ax.set_yticks([1, 10, 100, 1000], ["1", "10", "100", "1,000"])
        ax.xaxis.set_minor_locator(NullLocator())
        ax.yaxis.set_minor_locator(NullLocator())
        ax.tick_params(length=0, pad=6)
        ax.grid(axis="y", color=palette["grid"], lw=.8)
        ax.axvline(65, color=palette["muted"], lw=.8, ls=":", zorder=1)
        ax.axhline(1000, color=palette["amber"], lw=1.25, ls=":", zorder=2)
        ax.text(17, 820, "1 Gbit/s", size=9, color=palette["amber"], va="top")
        ax.text(65 * 1.07, .79, "AoI cap" if split else "AoI cap at 65 players",
                size=9, color=palette["muted"])
        for rate in rates:
            ax.plot(populations, [egress(n, rate, 1000) for n in populations],
                    color=palette["blue"], ls="-" if rate == 30 or split else (0, (4, 2)),
                    lw=2.05, label=f"Naive · {rate} Hz" if not split else "Naive")
            # Up to the cap the rates are identical to the naive curve.
            controlled = range(65, 1001)
            ax.plot(controlled, [egress(n, rate, 64) for n in controlled],
                    color=palette["teal"], ls="-" if rate == 30 or split else (0, (4, 2)),
                    lw=2.05, label=f"AoI-64 · {rate} Hz" if not split else "AoI-64")
        if split:
            ax.set_title(f"{rates[0]} Hz Snapshot rate", loc="left", fontsize=10, pad=9)
        ax.legend(loc="upper left", frameon=False, fontsize=9, handlelength=2.6,
                  ncols=1 if split else 2, borderaxespad=.45)

    axes[0].set_ylabel("Server egress (Mbit/s)", labelpad=8)
    fig.text(.54, .095, "Connected players per Instance", ha="center", color=palette["muted"])
    fig.text(.065, .025, "Derived player-only model. The two policies overlap up to the 64-record cap.",
             size=9, color=palette["muted"])
    save(fig, "f2-egress-split" if split else "f2-egress")


def snapshot_plot():
    fig = plt.figure(figsize=(7.2, 4.65))
    title(fig, "F3  /  WIRE FORMAT", "Inside a delta Snapshot",
          "Byte-aligned header followed by LSB-first entity records.")
    ax = fig.add_axes((.065, .11, .87, .67))
    ax.set(xlim=(-.12, 16.12), ylim=(0, 4.6))
    ax.axis("off")
    header = [("type", 1), ("server_tick", 4), ("server_ms", 4), ("flags", 1),
              ("baseline_tick", 4), ("entity_count", 2)]
    text_on_accent = "#ffffff" if theme == "light" else "#172137"
    ax.text(0, 4.21, "HEADER  /  16 bytes", size=10, weight="bold")
    x = 0
    for index, (label, size) in enumerate(header):
        fill = palette["grid"] if index % 2 == 0 else palette["paper"]
        ax.add_patch(Rectangle((x, 3.38), size, .64, edgecolor=palette["muted"],
                               facecolor=fill, linewidth=.65))
        ax.text(x + size / 2, 3.7, f"{label}\n{size} B", size=7.2 if size == 2 else 8, ha="center",
                va="center", family="monospace")
        x += size

    ax.text(0, 2.98, "POSITION-ONLY DELTAS  /  widths share one bit scale", size=10, weight="bold")
    for label, offset, y in [("Player", 10, 1.98), ("Projectile", 15, .98), ("Monster", 14, -.02)]:
        fields = [("2", 2, palette["ink"]), ("offset", offset, palette["blue"]),
                  ("mask", 5, palette["teal"]), ("qx", 16, palette["grid"]),
                  ("qy", 16, palette["grid"])]
        ax.text(0, y + .69, f"{label}   {sum(size for _, size, _ in fields)} bits",
                size=10, weight="bold")
        x = 0
        for index, (field, size, fill) in enumerate(fields):
            width = size * 16 / 54
            ax.add_patch(Rectangle((x, y), width, .49, edgecolor=palette["paper"], facecolor=fill,
                                   linewidth=1.1, clip_on=False))
            color = palette["paper"] if index == 0 else text_on_accent if index < 3 else palette["ink"]
            value = field if index == 0 else f"{field} {size} b"
            ax.text(x + width / 2, y + .245, value, size=8, ha="center",
                    va="center", family="monospace", color=color)
            x += width
    fig.text(.065, .034, "First field: kind (2 bits). qx and qy carry absolute quantized coordinates.",
             size=9, color=palette["muted"])
    save(fig, "f3-snapshot")


def certification_plot():
    fig = plt.figure(figsize=(7.2, 5.35))
    title(fig, "F6  /  LOAD TESTS", "Where the 200-player rung held",
          "30 Hz Arena on one CAX11, with a separate bot host for each campaign.")

    ax = fig.add_axes((.32, .54, .58, .22))
    ax.set(xlim=(10, 53), ylim=(-.55, 1.58))
    ax.set_title("A   Tick work at a fixed 225 players · Mac mini generator", loc="left", x=-.44,
                 pad=7, fontweight="bold", fontsize=11)
    ax.set_yticks([1, 0], ["Frozen baseline (15 runs)", "Tuned build (5 runs)"])
    ax.set_xticks([10, 20, 30, 40, 50], ["10", "20", "30", "40", "50 ms"])
    ax.tick_params(length=0, pad=5)
    ax.grid(axis="x", color=palette["grid"], lw=.8)
    ax.axvline(33.3, color=palette["amber"], ls=":", lw=1.3)
    ax.text(33.85, 1.42, "33.3 ms Tick budget", size=9, color=palette["amber"], va="center")
    for y, median, low, high in [(1, 35.89, 31.60, 48.31), (0, 23.53, 23.18, 25.69)]:
        ax.errorbar(median, y, xerr=[[median - low], [high - median]], fmt="o",
                    color=palette["blue"], markersize=6, lw=2, capsize=4, zorder=3)
        ax.text(median, y - .20, f"{median:.2f}", size=9, weight="bold",
                color=palette["blue"], ha="center", va="top")
    fig.text(.065, .438, "Dots show median Tick work p95 across runs. Whiskers show the min and max.",
             size=9, color=palette["muted"])

    ax = fig.add_axes((.065, .14, .835, .222))
    ax.set(xlim=(0, 10), ylim=(-.5, 2.58))
    ax.axis("off")
    ax.set_title("B   Six-gate results · Frankfurt generator", loc="left",
                 pad=11, fontsize=11, fontweight="bold")
    for y, label, runs, passes in [(2, "200 players · short", 5, 5),
                                   (1, "200 players · five-minute", 3, 3),
                                   (0, "225 players · short", 5, 4)]:
        ax.text(0, y, label, fontsize=10, va="center")
        for run in range(1, runs + 1):
            failed = y == 0 and run == 3
            ax.scatter(4.3 + .67 * (run - 1), y, s=36, linewidths=1.8,
                       marker="x" if failed else "o",
                       color=palette["red"] if failed else palette["teal"])
        ax.text(8.1, y, f"{passes}/{runs} passed", fontsize=10, weight="bold", va="center")
    fig.text(.065, .059, "Run 225-3: 37/1,800 Ticks over budget and 14,800 receive drops.",
             size=9, color=palette["red"])
    fig.text(.065, .026, "European runs used a 2 MiB receive request (4 MiB effective on Linux).",
             size=9, color=palette["muted"])
    save(fig, "f6-certification")


if __name__ == "__main__":
    for theme, palette in THEMES.items():
        with plt.rc_context({
            "font.family": "DejaVu Sans", "font.size": 10,
            "figure.facecolor": palette["paper"], "axes.facecolor": palette["paper"],
            "text.color": palette["ink"], "axes.labelcolor": palette["muted"],
            "xtick.color": palette["muted"], "ytick.color": palette["muted"],
            "axes.edgecolor": palette["grid"], "axes.spines.top": False,
            "axes.spines.right": False, "axes.spines.left": False,
        }):
            egress_plot()
            egress_plot(split=True)
            snapshot_plot()
            certification_plot()
