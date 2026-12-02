"""Rise/fall measurement and channel math on synthetic waveforms.

Linear ramps have an exact answer: a ramp that takes T to go base->top has a
10-90 % rise time of 0.8 T. Each test builds the waveform that exercises one
failure mode (noise at a threshold, overshoot, a record cut mid-edge).
"""

import numpy as np
import pytest

from common import waveform_export
from common.waveform_measure import (Trace, WaveformError, analyze_file, channel_math, load,
                                     measure_edges, parse_math, top_base)

DT = 1e-9  # 1 GS/s


def _trapezoid(rise=100e-9, fall=50e-9, high_time=1e-6, low_time=1e-6, periods=3,
               lo=0.0, hi=3.3, lead=500e-9):
    """Square-ish wave with linear edges, starting `lead` seconds into a low plateau."""
    seg_t, seg_y = [], []
    def ramp(duration, a, b):
        n = int(round(duration / DT))
        seg_y.append(np.linspace(a, b, n, endpoint=False))
    ramp(lead, lo, lo)
    for _ in range(periods):
        ramp(rise, lo, hi)
        ramp(high_time, hi, hi)
        ramp(fall, hi, lo)
        ramp(low_time, lo, lo)
    y = np.concatenate(seg_y)
    return Trace("CH1", np.arange(len(y)) * DT, y)


def test_linear_edges_exact():
    r = measure_edges(_trapezoid(rise=100e-9, fall=50e-9))
    rise, fall = r.summary("rise"), r.summary("fall")
    assert rise["count"] == 3 and fall["count"] == 3
    assert rise["mean"] == pytest.approx(80e-9, rel=0.02)
    assert fall["mean"] == pytest.approx(40e-9, rel=0.02)
    assert not r.undersampled


def test_20_80_refs():
    r = measure_edges(_trapezoid(rise=100e-9), ref_pct=(20, 80))
    assert r.summary("rise")["mean"] == pytest.approx(60e-9, rel=0.02)


def test_noise_does_not_create_false_edges():
    trace = _trapezoid()
    rng = np.random.default_rng(0)
    trace.y = trace.y + rng.normal(0, 0.05, len(trace.y))  # ~1.5 % of swing
    r = measure_edges(trace)
    assert r.summary("rise")["count"] == 3
    assert r.summary("fall")["count"] == 3
    assert r.summary("rise")["mean"] == pytest.approx(80e-9, rel=0.1)


def test_overshoot_does_not_move_top():
    trace = _trapezoid(hi=3.3)
    y = trace.y.copy()
    # a 20 ns, +0.8 V spike right after each rising edge
    for i in np.flatnonzero(np.diff((y >= 3.3).astype(int)) == 1):
        y[i + 1:i + 21] += 0.8
    trace.y = y
    top, base = top_base(trace.y)
    assert top == pytest.approx(3.3, abs=0.05)
    assert base == pytest.approx(0.0, abs=0.05)


def test_record_cut_mid_edge_is_not_counted():
    full = _trapezoid(lead=0, periods=2)
    start = int(50e-9 / DT)  # begin halfway up the first rising edge
    cut = Trace("CH1", full.t[start:], full.y[start:])
    r = measure_edges(cut, levels=(3.3, 0.0))
    assert r.summary("rise")["count"] == 1
    assert r.summary("fall")["count"] == 2


def test_undersampled_flag():
    r = measure_edges(_trapezoid(rise=2e-9, fall=2e-9))
    assert r.undersampled


def test_flat_signal_raises():
    with pytest.raises(WaveformError):
        measure_edges(Trace("CH1", np.arange(10.0), np.ones(10)))


def test_differential_math():
    p = _trapezoid(lo=0.0, hi=1.0)
    n = Trace("CH2", p.t, 1.0 - p.y)          # complementary leg
    traces = {"CH1": p, "CH2": n}
    diff = channel_math(traces, "CH1 - CH2")
    assert diff.name == "CH1-CH2"
    assert diff.y.min() == pytest.approx(-1.0) and diff.y.max() == pytest.approx(1.0)
    # the differential swing is 2 V, so the ramp is twice as steep: same 0.8 T
    assert measure_edges(diff).summary("rise")["mean"] == pytest.approx(80e-9, rel=0.02)
    np.testing.assert_allclose(channel_math(traces, "ch1+ch2").y, 1.0)


def test_math_rejects_mismatched_time_base():
    a = Trace("CH1", np.arange(10) * 1e-9, np.zeros(10))
    b = Trace("CH2", np.arange(10) * 2e-9, np.zeros(10))
    with pytest.raises(WaveformError, match="time base"):
        channel_math({"CH1": a, "CH2": b}, "CH1-CH2")


def test_math_unknown_channel_and_bad_expr():
    traces = {"CH1": _trapezoid()}
    with pytest.raises(WaveformError, match="No channel"):
        channel_math(traces, "CH1-CH3")
    with pytest.raises(WaveformError, match="parse"):
        channel_math(traces, "CH1*CH2")


def _waves(trace, ch2_y):
    pre = {"x_origin": 0.0, "x_increment": DT, "y_increment": 1e-3}
    return {1: {"x": trace.t, "y": trace.y, "preamble": pre},
            2: {"x": trace.t, "y": ch2_y, "preamble": pre}}


@pytest.mark.parametrize("fmt", ["csv", "mat"])
def test_round_trip_from_waveform_export(tmp_path, fmt):
    trace = _trapezoid()
    path = str(tmp_path / f"cap.{fmt}")
    waveform_export.write(path, _waves(trace, 3.3 - trace.y), fmt)
    traces = load(path)
    assert set(traces) == {"CH1", "CH2"}
    assert measure_edges(traces["CH1"]).summary("rise")["mean"] == pytest.approx(80e-9, rel=0.02)
    assert measure_edges(channel_math(traces, "CH1-CH2")).summary("rise")["count"] == 3


def test_parse_math():
    assert parse_math("") == []
    assert parse_math(" CH1-CH2 , CH3+CH4;") == ["CH1-CH2", "CH3+CH4"]


def test_analyze_file_keeps_going_past_a_flat_channel(tmp_path):
    trace = _trapezoid()
    path = str(tmp_path / "cap.csv")
    waveform_export.write(path, _waves(trace, np.full(len(trace.y), 1.8)), "csv")  # CH2 = DC rail
    results = dict((t.name, r) for t, r in analyze_file(path, math=["CH1-CH2"]))
    assert set(results) == {"CH1", "CH2", "CH1-CH2"}
    assert isinstance(results["CH2"], str) and "no swing" in results["CH2"]
    assert results["CH1"].summary("rise")["count"] == 3
    assert results["CH1-CH2"].summary("fall")["count"] == 3
    with pytest.raises(WaveformError):
        analyze_file(path, math=["CH1-CH9"])
