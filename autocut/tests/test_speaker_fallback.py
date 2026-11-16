"""Speaker detection that copes with the material: a stereo mix is not two mics,
and when the chosen way cannot work here the other one is used."""
import numpy as np
import pytest

from autocut import mics, pipeline
from autocut.diarize import DiarizationError, Segment


def turns(n=6000, seed=0):
    """Two people taking turns (20 ms frames): each loud on their own mic, bleed on the other."""
    rng = np.random.default_rng(seed)
    a = np.full(n, -60.0)
    b = np.full(n, -60.0)
    for k in range(0, n, 500):
        on = slice(k, k + 450)
        if (k // 500) % 2:
            b[on], a[on] = -20 + rng.normal(0, 3, 450), -38 + rng.normal(0, 3, 450)
        else:
            a[on], b[on] = -20 + rng.normal(0, 3, 450), -38 + rng.normal(0, 3, 450)
    return a + rng.normal(0, 0.5, n), b + rng.normal(0, 0.5, n)


class TL:
    def __init__(self, levels):
        self.levels = levels


def test_separate_mics_still_find_two_people():
    a, b = turns()
    segs = mics._finish(TL({"MIC 1": a, "MIC 2": b}), {"mic_margin_db": 10})
    talk = {}
    for s in segs:
        talk[s.speaker] = talk.get(s.speaker, 0) + s.duration
    assert set(talk) == {"MIC 1", "MIC 2"}
    assert all(40 < t < 70 for t in talk.values())        # each about half of 120 s


def test_stereo_mix_is_not_two_mics():
    a, _ = turns()
    copy = a - 3.0 + np.random.default_rng(1).normal(0, 0.3, len(a))   # same sound, lower gain
    kept, dropped = mics.drop_copies({"MIC 1": a, "MIC 2": copy})
    assert list(kept) == ["MIC 1"] and dropped == ["MIC 2"]
    with pytest.raises(DiarizationError, match="same sound"):
        mics._finish(TL({"MIC 1": a, "MIC 2": copy}), {"mic_margin_db": 10})


def test_mics_that_all_hear_everyone_are_refused():
    a, _ = turns()
    rng = np.random.default_rng(2)
    b = np.where(a > -50, -22 + rng.normal(0, 4, len(a)), -60.0)   # loud whenever anyone talks
    with pytest.raises(DiarizationError, match="hears everyone"):
        mics._finish(TL({"MIC 1": a, "MIC 2": b}), {"mic_margin_db": 10})


class Ref:
    wav16k, fp, duration = "ref.wav", "fp", 100.0


def _fake(monkeypatch, mic_result, ai_result):
    def run(result):
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(pipeline.mics, "from_takes", lambda *a, **k: run(mic_result))
    monkeypatch.setattr(pipeline, "diarize", lambda *a, **k: run(ai_result))


def test_mics_fall_back_to_ai(monkeypatch, tmp_path):
    ai = [Segment(0, 10, "SPEAKER_00")]
    _fake(monkeypatch, DiarizationError("same sound"), ai)
    assert pipeline.find_speakers([], Ref, (0, 100), {"method": "mics"}, None, tmp_path, None, False) == ai


def test_ai_without_model_falls_back_to_mics(monkeypatch, tmp_path):
    m = [Segment(0, 10, "MIC 1")]
    _fake(monkeypatch, m, DiarizationError("diarization model is not installed on this Mac"))
    assert pipeline.find_speakers([], Ref, (0, 100), {"method": "ai"}, None, tmp_path, None, False) == m


def test_both_failing_says_why(monkeypatch, tmp_path):
    _fake(monkeypatch, DiarizationError("same sound"), DiarizationError("model is not installed"))
    with pytest.raises(DiarizationError) as e:
        pipeline.find_speakers([], Ref, (0, 100), {"method": "ai"}, None, tmp_path, None, False)
    assert "same sound" in str(e.value) and "not installed" in str(e.value)
