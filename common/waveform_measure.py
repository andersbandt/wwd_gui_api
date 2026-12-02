"""Offline measurements on waveform files written by common/waveform_export.py.

Loads a capture (.csv or .mat), does simple channel math (CH1 - CH2 for a
differential signal, CH1 + CH2), and measures rise and fall times.

Rise/fall follow the scope convention (IEEE 181): `top` and `base` are the two
settled levels found from a histogram, not the raw max/min, so overshoot and
ringing don't move the reference levels. An edge is timed between the 10 % and
90 % levels of that swing (configurable, e.g. 20/80), with linear interpolation
between samples.

Ad-hoc use from a shell:

    python -m common.waveform_measure capture_001.csv
    python -m common.waveform_measure capture_001.csv --math "CH1-CH2" --plot
"""

import argparse
import os
import re
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

MATH_OPS = {"+": np.add, "-": np.subtract}

# An edge spanning fewer samples than this is sample-rate limited: the
# interpolated time is mostly a guess. Scopes warn about the same thing.
MIN_SAMPLES_PER_EDGE = 4


class WaveformError(ValueError):
    """The file or the request doesn't make sense (unknown channel, mismatched time bases...)."""


# ── Loading ───────────────────────────────────────────────────────────────────

@dataclass
class Trace:
    name: str
    t: np.ndarray
    y: np.ndarray


def load(path):
    """Return {channel_name: Trace} from a waveform_export .csv or .mat file."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        return _load_csv(path)
    if ext == ".mat":
        return _load_mat(path)
    raise WaveformError(f"Unsupported waveform file '{path}' (expected .csv or .mat)")


def _load_csv(path):
    df = pd.read_csv(path)
    traces = {}
    for col in df.columns:
        if not re.fullmatch(r"CH\d+", col):
            continue
        tcol = "time_s" if "time_s" in df.columns else f"time_{col}_s"
        if tcol not in df.columns:
            raise WaveformError(f"No time column for {col} in {path}")
        pair = df[[tcol, col]].dropna()  # unequal-length channels are NaN-padded
        traces[col] = Trace(col, pair[tcol].to_numpy(float), pair[col].to_numpy(float))
    if not traces:
        raise WaveformError(f"No CHn columns in {path}")
    return traces


def _load_mat(path):
    from scipy.io import loadmat
    data = loadmat(path)
    traces = {}
    for key in sorted(k for k in data if re.fullmatch(r"CH\d+", k)):
        tkey = "t" if "t" in data else f"t_{key}"
        if tkey not in data:
            raise WaveformError(f"No time vector for {key} in {path}")
        traces[key] = Trace(key, np.ravel(data[tkey]).astype(float),
                            np.ravel(data[key]).astype(float))
    if not traces:
        raise WaveformError(f"No CHn variables in {path}")
    return traces


# ── Channel math ──────────────────────────────────────────────────────────────

def channel_math(traces, expr):
    """Evaluate "A+B" / "A-B" (e.g. "CH1-CH2") and return the result as a new Trace.

    Both channels must share a time base: subtracting samples taken at
    different instants would produce a plausible-looking but wrong waveform,
    so this refuses rather than resampling silently.
    """
    m = re.fullmatch(r"\s*(\w+)\s*([+-])\s*(\w+)\s*", expr)
    if not m:
        raise WaveformError(f"Can't parse '{expr}' (expected e.g. CH1-CH2 or CH1+CH2)")
    a_name, op, b_name = m.groups()
    a, b = _get(traces, a_name), _get(traces, b_name)
    if len(a.t) != len(b.t) or not np.allclose(a.t, b.t, rtol=0, atol=_dt(a) * 1e-3):
        raise WaveformError(f"{a_name} and {b_name} don't share a time base; "
                            "capture them in one acquisition")
    name = f"{a_name}{op}{b_name}"
    return Trace(name, a.t, MATH_OPS[op](a.y, b.y))


def _get(traces, name):
    try:
        return traces[name.upper()]
    except KeyError:
        raise WaveformError(f"No channel '{name}' (have {', '.join(traces)})") from None


def _dt(trace):
    return float(np.median(np.diff(trace.t))) if len(trace.t) > 1 else 0.0


# ── Levels ────────────────────────────────────────────────────────────────────

def top_base(y, bins=256):
    """Settled high and low levels: the histogram mode of each half of the range.

    Falls back to max/min when a half has no clear plateau (a sine or
    triangle wave), which is what scopes do too.
    """
    y = np.asarray(y, dtype=float)
    lo, hi = float(np.min(y)), float(np.max(y))
    if hi == lo:
        return hi, lo
    mid = (hi + lo) / 2
    return _mode(y[y >= mid], bins, fallback=hi), _mode(y[y < mid], bins, fallback=lo)


def _mode(values, bins, fallback):
    if len(values) == 0:
        return fallback
    counts, edges = np.histogram(values, bins=bins // 2)
    peak = int(np.argmax(counts))
    # A real plateau holds a meaningful share of the half's samples; a flat
    # histogram means there isn't one.
    if counts[peak] < 0.05 * len(values):
        return fallback
    in_bin = values[(values >= edges[peak]) & (values <= edges[peak + 1])]
    return float(np.mean(in_bin))


# ── Edges ─────────────────────────────────────────────────────────────────────

@dataclass
class Edge:
    kind: str        # "rise" or "fall"
    t_start: float   # crossing of the first reference level (low for rise, high for fall)
    t_end: float     # crossing of the second
    samples: int     # samples spanned; < MIN_SAMPLES_PER_EDGE means undersampled

    @property
    def duration(self):
        return self.t_end - self.t_start


@dataclass
class EdgeReport:
    channel: str
    top: float
    base: float
    low_level: float
    high_level: float
    ref_pct: tuple
    edges: list = field(default_factory=list)
    sample_interval: float = 0.0

    def times(self, kind):
        return np.array([e.duration for e in self.edges if e.kind == kind])

    def summary(self, kind):
        """{count, mean, min, max, std} for 'rise' or 'fall'; values None when no edges."""
        d = self.times(kind)
        if len(d) == 0:
            return {"count": 0, "mean": None, "min": None, "max": None, "std": None}
        return {"count": len(d), "mean": float(d.mean()), "min": float(d.min()),
                "max": float(d.max()), "std": float(d.std())}

    @property
    def undersampled(self):
        return any(e.samples < MIN_SAMPLES_PER_EDGE for e in self.edges)


def measure_edges(trace, ref_pct=(10, 90), levels=None):
    """Find every complete rising and falling edge in `trace`.

    `levels` overrides the automatic (top, base) pair, e.g. for a signal whose
    plateaus the histogram can't find. An edge counts only once the signal has
    gone fully from one reference level to the other, so noise wiggling
    around a single threshold can't create false edges, and a record that
    starts or ends mid-transition doesn't report a partial one.
    """
    lo_pct, hi_pct = ref_pct
    if not 0 <= lo_pct < hi_pct <= 100:
        raise WaveformError(f"Bad reference levels {ref_pct}")
    top, base = levels if levels is not None else top_base(trace.y)
    if top <= base:
        raise WaveformError(f"{trace.name}: no swing to measure (top {top:g} <= base {base:g})")
    swing = top - base
    low = base + swing * lo_pct / 100
    high = base + swing * hi_pct / 100

    t, y = trace.t, trace.y
    # -1 at/below low, +1 at/above high, 0 in between (ignored: that's the edge itself)
    state = np.where(y <= low, -1, np.where(y >= high, 1, 0))
    idx = np.flatnonzero(state)
    edges = []
    if len(idx) > 1:
        s = state[idx]
        for k in np.flatnonzero(s[1:] != s[:-1]):
            i, j = idx[k], idx[k + 1]  # last sample on one side, first on the other
            if s[k] == -1:   # rising: leaves low between i,i+1; reaches high between j-1,j
                t0, t1 = _cross(t, y, i, low), _cross(t, y, j - 1, high)
                edges.append(Edge("rise", t0, t1, j - i))
            else:            # falling: leaves high between i,i+1; reaches low between j-1,j
                t0, t1 = _cross(t, y, i, high), _cross(t, y, j - 1, low)
                edges.append(Edge("fall", t0, t1, j - i))

    return EdgeReport(trace.name, top, base, low, high, tuple(ref_pct), edges, _dt(trace))


def _cross(t, y, i, level):
    """Time where y crosses `level` between samples i and i+1 (linear interpolation)."""
    y0, y1 = y[i], y[i + 1]
    if y1 == y0:
        return float(t[i])
    return float(t[i] + (level - y0) / (y1 - y0) * (t[i + 1] - t[i]))


# ── Plot ──────────────────────────────────────────────────────────────────────

def plot_edges(trace, report, ax=None, show=True):
    """Waveform with base/top and reference levels, and each measured edge shaded."""
    import matplotlib.pyplot as plt
    if ax is None:
        _, ax = plt.subplots(figsize=(11, 4.5))
    t_scale, t_unit = _time_scale(trace.t)
    ax.plot(trace.t * t_scale, trace.y, lw=1, color="tab:blue", label=trace.name)
    lo_pct, hi_pct = report.ref_pct
    for val, style, label in ((report.top, "-", "top"), (report.base, "-", "base"),
                              (report.high_level, "--", f"{hi_pct:g}%"),
                              (report.low_level, "--", f"{lo_pct:g}%")):
        ax.axhline(val, ls=style, lw=0.8, color="gray")
        ax.annotate(label, (1.0, val), xycoords=("axes fraction", "data"),
                    fontsize=8, color="gray", xytext=(3, 0), textcoords="offset points",
                    va="center")
    for e in report.edges:
        color = "tab:green" if e.kind == "rise" else "tab:red"
        ax.axvspan(e.t_start * t_scale, e.t_end * t_scale, color=color, alpha=0.25, lw=0)
    rise, fall = report.summary("rise"), report.summary("fall")
    title = f"{trace.name}: rise {_fmt_s(rise['mean'])} (n={rise['count']}), " \
            f"fall {_fmt_s(fall['mean'])} (n={fall['count']})"
    if report.undersampled:
        title += "  [undersampled: raise the sample rate]"
    ax.set_title(title)
    ax.set_xlabel(f"time ({t_unit})")
    ax.set_ylabel("V")
    ax.grid(True, alpha=0.3)
    if show:
        plt.show()
    return ax


def _time_scale(t):
    span = float(np.max(np.abs(t))) if len(t) else 0.0
    for scale, unit in ((1e9, "ns"), (1e6, "us"), (1e3, "ms")):
        if span * scale < 1000:
            return scale, unit
    return 1.0, "s"


def _fmt_s(seconds):
    if seconds is None:
        return "--"
    if abs(seconds) < 1e-12:  # interpolation noise, not a real spread
        return "0 ps"
    for scale, unit in ((1e12, "ps"), (1e9, "ns"), (1e6, "us"), (1e3, "ms")):
        if abs(seconds) * scale < 1000:
            return f"{seconds * scale:.3g} {unit}"
    return f"{seconds:.3g} s"


# ── CLI ───────────────────────────────────────────────────────────────────────

def format_report(report):
    lines = [f"{report.channel}: base {report.base:.4g} V, top {report.top:.4g} V, "
             f"refs {report.ref_pct[0]:g}/{report.ref_pct[1]:g}% "
             f"({report.low_level:.4g} / {report.high_level:.4g} V), "
             f"sample interval {_fmt_s(report.sample_interval)}"]
    for kind in ("rise", "fall"):
        s = report.summary(kind)
        if s["count"]:
            lines.append(f"  {kind:4s}: mean {_fmt_s(s['mean'])}  min {_fmt_s(s['min'])}  "
                         f"max {_fmt_s(s['max'])}  std {_fmt_s(s['std'])}  (n={s['count']})")
        else:
            lines.append(f"  {kind:4s}: no complete edges")
    if report.undersampled:
        lines.append(f"  WARNING: some edges span < {MIN_SAMPLES_PER_EDGE} samples; "
                     "times are sample-rate limited")
    return "\n".join(lines)


def parse_math(text):
    """Split a user's "CH1-CH2, CH3+CH4" into expressions (blank -> none)."""
    return [part.strip() for part in re.split(r"[,;]", text or "") if part.strip()]


def analyze_file(path, channels=None, math=(), ref_pct=(10, 90)):
    """Load `path`, add math traces, measure edges on each.

    Returns a list of (trace, report_or_error_message). A channel with nothing
    to measure (a DC rail, a flat line) gets a message instead of aborting the
    others. A bad file, channel name or math expression still raises
    WaveformError: that's a mistake in the request, not in the data.
    """
    traces = load(path)
    selected = [_get(traces, c) for c in channels] if channels else list(traces.values())
    selected += [channel_math(traces, expr) for expr in math]
    results = []
    for trace in selected:
        try:
            results.append((trace, measure_edges(trace, ref_pct=ref_pct)))
        except WaveformError as e:
            results.append((trace, str(e)))
    return results


def plot_results(results, show=True):
    """One figure per measured trace (traces that errored are skipped)."""
    import matplotlib.pyplot as plt
    for trace, report in results:
        if isinstance(report, EdgeReport):
            plot_edges(trace, report, show=False)
    if show:
        plt.show()


def main(argv=None):
    p = argparse.ArgumentParser(description="Rise/fall times and channel math on a waveform file")
    p.add_argument("path", help=".csv or .mat written by the OSC tab's Waveform data option")
    p.add_argument("-c", "--channel", action="append",
                   help="channel to measure (repeatable; default: all)")
    p.add_argument("-m", "--math", action="append", default=[],
                   help='channel math to add and measure, e.g. "CH1-CH2" (repeatable)')
    p.add_argument("--refs", default="10,90", help="reference levels in %% (default 10,90)")
    p.add_argument("--plot", action="store_true", help="plot each measured trace")
    args = p.parse_args(argv)

    refs = tuple(float(v) for v in args.refs.split(","))
    results = analyze_file(args.path, args.channel, args.math, refs)
    for trace, report in results:
        print(format_report(report) if isinstance(report, EdgeReport) else f"{trace.name}: {report}")
    if args.plot:
        plot_results(results)


if __name__ == "__main__":
    main()
