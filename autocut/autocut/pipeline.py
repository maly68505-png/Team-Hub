"""Runs the stages in order, with caching in <project>/_autocut/."""
from __future__ import annotations

import copy
import json
import time
from pathlib import Path

from . import config as config_mod
from .cutlogic import (breakdown, keep_ranges, plan_cuts, restrict_cameras, silence_frames, speech_mask,
                       summarize)
from .diarize import clip_segments, diarize, speaker_stats, write_speakers_json
from .log import banner, log, setup
from .probe import require_tools
from .report import write_cuts_csv
from .scan import WORK_DIR, scan
from .sync import SyncResult, report_sync, write_sync_csv
from .takes import build_reference_takes, group_takes, place
from .timecode import fmt_seconds, parse_time
from .timeline import TimeMap, Timeline
from . import audiocheck, automap, mediacheck, mics, split, topics, transcribe, xmeml, xmlcut

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NEED_MAPPING = 2
EXIT_LOW_SYNC = 3

STAGES = ("scan", "check", "sync", "diarize", "run")


def _test_suffix(t0: float, t1: float) -> str:
    return "_" + fmt_seconds(t0).replace(":", "").split(".")[0] + f"_{int(round(t1 - t0))}s"


def _test_name(t0: float, t1: float) -> str:
    return f" TEST {fmt_seconds(t0)[:8]} +{fmt_seconds(t1 - t0)[3:8]}"


def prepare_split(project, cfg: dict) -> None:
    """output.split_channels: mono copies of multichannel clean files for Premiere."""
    if not cfg["output"].get("split_channels"):
        return
    ch = cfg.get("audio_channel")
    for t in project.takes:
        for f in t.files:
            if split.needs_split(f):
                only = [ch] if ch and ch <= f.audio_channels else None
                project.split[f.path] = split.split_channels(f, project.workdir / "audio", only)


PARK_GAP_S = 5.0


def park_unsynced(project, syncs: dict, end: float) -> tuple[dict, float]:
    """Clips that could not be synced (weak or no match, not fixed by hand) go
    one after another AFTER the end of the timeline, instead of at a guess."""
    out = dict(syncs)
    cursor = end + PARK_GAP_S
    parked = []
    for clip in project.all_clips():
        r = syncs[clip.rel]
        if not r.low or r.method == "override":
            continue
        out[clip.rel] = SyncResult(clip.rel, r.duration, offset=cursor, confidence=r.confidence, low=True,
                                   method="parked", notes=r.notes + ["not synced — placed after the end"])
        parked.append(clip.rel)
        cursor += r.duration + PARK_GAP_S
    if not parked:
        return out, end
    log.warning("%d clip(s) could not be synced and are placed AFTER the end of the timeline "
                "(red label): %s", len(parked), ", ".join(parked))
    return out, cursor - PARK_GAP_S


def write_synced(project, syncs, window, is_test: bool, cfg: dict, out_dir: Path) -> Path:
    """Sync only: every camera on its own track, synced, nothing cut."""
    banner("Output: synced timeline (no cut)")
    t0, t1 = window
    if not is_test:
        syncs, end = park_unsynced(project, syncs, t1)
        window = (t0, max(t1, end))
    tl = Timeline(project, syncs, window, use_low=True)
    suffix = _test_suffix(t0, t1) if is_test else ""
    xml_p = out_dir / f"synced{suffix}.xml"
    name = "autocut synced" + (_test_name(t0, t1) if is_test else "") + time.strftime(" %H.%M")
    prepare_split(project, cfg)
    xmeml.write(xml_p, project, tl, None, cfg, name)
    xmeml.write_multicam(out_dir / f"multicam_ALL{suffix}.xml", project, tl, cfg,
                         "autocut multicam" + (_test_name(t0, t1) if is_test else "") + time.strftime(" %H.%M"))
    lows = [r.rel for r in syncs.values() if r.low and r.method not in ("failed", "parked")]
    if lows:  # test segments keep their guesses (no parking there)
        log.warning("%d clip(s) with LOW sync confidence are on their tracks with a red label: %s",
                    len(lows), ", ".join(lows))
    log.info("Synced XML: %s", xml_p)
    log.info("In Premiere: File > Import > %s", xml_p.name)
    return xml_p


def write_person_multicams(project, syncs, window, cfg: dict, out_dir: Path, suffix: str) -> list[Path]:
    """One sequence per person mapped to 2+ cameras: only that person's cameras,
    stacked and synced, with the clean audio — in Premiere: nest it and enable
    Multi-Camera to switch between that person's angles."""
    import dataclasses
    import re
    written = []
    for spk, v in speaker_cameras(cfg["speakers"], project.long_camera).items():
        cams = [c for c in (v if isinstance(v, list) else [v]) if c in project.cameras]
        cams = list(dict.fromkeys(cams))
        if len(cams) < 2:
            continue
        sub = dataclasses.replace(project, cameras={c: project.cameras[c] for c in cams}, long_camera=cams[0])
        tl = Timeline(sub, syncs, window, use_low=False)
        p = out_dir / f"multicam_{re.sub(r'[^0-9A-Za-z_-]+', '_', spk)}{suffix}.xml"
        xmeml.write(p, sub, tl, None, cfg, f"{spk} multicam ({', '.join(cams)})" + time.strftime(" %H.%M"))
        written.append(p)
        log.info("Multicam of %s (%s): %s", spk, ", ".join(cams), p.name)
    return written


def check_speakers(segs, cams: list[str], cfg: dict, workdir: Path, wav16k: Path, rate,
                   suggested: dict | None = None) -> int | None:
    """speakers.json + samples; an exit code when the speaker mapping is wrong or missing."""
    dcfg = cfg["diarization"]
    mapping = cfg["speakers"]
    speakers_json = workdir / "speakers.json"
    write_speakers_json(speakers_json, segs, rate, wav16k, cams, mapping,
                        float(dcfg["min_speaker_seconds"]), suggested)
    stats = speaker_stats(segs)
    log.info("Speakers (%d):", len(stats))
    for spk, total in stats.items():
        log.info("  %-14s %7.1fs  -> %s", spk, total, mapping.get(spk, "(not mapped)"))
    log.info("speakers.json: %s (samples in %s)", speakers_json, workdir / "speaker_samples")

    bad = {k: v for k, v in mapping.items() if any(x != "long" and x not in cams for x in targets(v))}
    if bad:
        log.error("config speakers map to unknown cameras: %s (cameras: %s, or 'long')",
                  bad, ", ".join(cams))
        return EXIT_ERROR
    for k in mapping:
        if k not in stats:
            log.warning("config maps '%s' but diarization has no such label — stale mapping?", k)
    missing = [s for s, t in stats.items()
               if s not in mapping and t >= float(dcfg["min_speaker_seconds"])]
    if missing:
        log.warning("")
        log.warning("Speaker mapping needed for: %s", ", ".join(missing))
        log.warning("Listen to the samples listed in %s, then add to config.yaml:", speakers_json)
        for spk in stats:
            log.warning("    %s: %s", spk, mapping.get(spk, "<camera folder or long>"))
        log.warning("and run again. Stopping here.")
        return EXIT_NEED_MAPPING
    return None


def find_speakers(takes, ref, window, dcfg: dict, mix_channel, workdir: Path, rttm, diarize_full):
    """Who talks when: the chosen way first, the other one when it cannot work here
    (no AI model on this Mac, mics that all carry the same sound), so a run does not
    stop over a choice the material does not suit."""
    from .diarize import DiarizationError

    def by_mics():
        banner("4. Speakers from the recorder's mic channels")
        return mics.from_takes(takes, ref.duration, dcfg, mix_channel, workdir)

    def by_ai():
        banner("4. Diarization")
        return diarize(ref.wav16k, ref.fp, ref.duration, window, dcfg, workdir, rttm, diarize_full)

    if rttm:
        return by_ai()
    ways = [("mics", by_mics), ("ai", by_ai)]
    if dcfg["method"] != "mics":
        ways.reverse()
    errors = []
    for name, way in ways:
        try:
            segs = way()
        except DiarizationError as e:
            log.warning("Speaker detection %s did not work: %s", "from the mics" if name == "mics" else "(AI)", e)
            errors.append(str(e))
            continue
        if errors:
            log.warning("-> used the speaker detection %s instead", "from the mics" if name == "mics" else "(AI)")
        return segs
    raise DiarizationError("no speaker detection works on this material:\n  - " + "\n  - ".join(errors))


def targets(v) -> list[str]:
    return v if isinstance(v, list) else [v]


def speaker_cameras(mapping: dict, long_camera: str) -> dict:
    def resolve(v):
        out = [long_camera if x == "long" else x for x in targets(v)]
        return out if len(out) > 1 else out[0]
    return {spk: resolve(v) for spk, v in mapping.items()}


def silence_map(n: int, segs, window, rate, quiet, cc: dict) -> TimeMap:
    """Identity, or the kept frames when cut.remove_silence is on."""
    if not cc["remove_silence"]:
        return TimeMap(n)
    t0, t1 = window
    sound = speech_mask(clip_segments(segs, t0, t1), window, rate) | ~quiet
    max_pause = max(float(cc["silence_max"]), 2 * float(cc["silence_pad"]) + 1 / rate.float)
    tm = TimeMap(n, keep_ranges(sound, rate, max_pause, float(cc["silence_pad"])))
    log.info("Silence removal: pauses over %.2fs shortened — %s removed, %s -> %s",
             max_pause, fmt_seconds(tm.removed / rate.float),
             fmt_seconds(n / rate.float), fmt_seconds(tm.total / rate.float))
    return tm


def seq_frame(t: float, t0: float, rate, tm: TimeMap) -> int | None:
    """Clean-audio seconds -> frame on the output sequence (the next kept frame when
    t falls in removed silence; None outside the sequence)."""
    f = rate.frames(t - t0)
    n = tm.total + tm.removed
    if f < 0 or f >= n:
        return None
    parts = tm.split(f, n)
    return parts[0][0] if parts else None


def speaker_names(cfg: dict, long_camera: str | None) -> dict:
    """Speaker label -> the name shown in the transcript (its camera)."""
    out = {}
    for spk, cams in (cfg.get("speakers") or {}).items():
        cams = cams if isinstance(cams, list) else [cams]
        names = [long_camera if c == "long" else c for c in cams if c]
        if names:
            out[spk] = names[0]
    return out


def transcript_outputs(sentences, window, rate, tm: TimeMap, cfg: dict, out_dir: Path, suffix: str,
                       tc_base: int, names: dict) -> tuple[list, int]:
    """transcript*.json/.srt/.txt; returns (topic markers, number of topics)."""
    if sentences is None:
        return [], 0
    t0 = window[0]
    tcfg = cfg["transcript"]
    transcribe.save_json(out_dir / f"transcript{suffix}.json", sentences)
    n = transcribe.write_srt(out_dir / f"transcript{suffix}.srt", sentences, t0, rate, tm,
                             int(tcfg["srt_max_chars"]))
    transcribe.write_txt(out_dir / f"transcript{suffix}.txt", sentences, t0, rate, tc_base, tm, names)
    log.info("Subtitles: %s (%d cues)", out_dir / f"transcript{suffix}.srt", n)
    markers = []
    if tcfg.get("topics", True):
        found = topics.find_topics(sentences, float(tcfg["topic_min_minutes"]))
        for i, (t, title) in enumerate(found, 1):
            f = seq_frame(t, t0, rate, tm)
            if f is not None:
                markers.append((f, f"{i}. {title}", "topic"))
        log.info("Topics: %d marker(s)", len(markers))
    return markers, len(markers)


def media_markers(res: dict | None, window, rate, tm: TimeMap) -> list:
    out = []
    for t, name, comment in mediacheck.markers(res or {}):
        f = seq_frame(t, window[0], rate, tm)
        if f is not None:
            out.append((f, name, comment))
    return out


def heavy_steps(project, syncs, ref, window, cfg: dict, workdir: Path, out_dir: Path, segs,
                video: bool = True):
    """Picture check + speech to text (both cached; neither ever stops the cut)."""
    media = None
    if cfg["check"]["video"] and video:
        try:
            media = mediacheck.run_media_check(project, workdir, out_dir, float(cfg["check"]["sample_every"]), syncs)
        except Exception as e:  # noqa: BLE001 — a check must never stop the cut
            log.warning("picture check skipped: %s", e)
    return media, transcribe.run_stage(ref, window, cfg, workdir, segs)


def run(project_dir: Path, until: str = "run", config_path: Path | None = None,
        start: str | None = None, duration: str | None = None, rttm: Path | None = None,
        diarize_full: bool = False, allow_low_confidence: bool = False,
        verbose: bool = False) -> int:
    project_dir = Path(project_dir).resolve()
    if xmlcut.is_xml(project_dir):  # a sequence already synced in Premiere
        workdir = xmlcut.workdir_for(project_dir)
        setup(workdir / "autocut.log", verbose)
        log.info("autocut — synced sequence %s", project_dir)
        cfg_p = Path(config_path or workdir / "config.yaml")
        cfg = config_mod.load(cfg_p, require_long=False) if cfg_p.exists() else copy.deepcopy(config_mod.DEFAULTS)
        require_tools()
        return xmlcut.run_xml(project_dir, cfg, until, start, duration, rttm, diarize_full)
    workdir = project_dir / WORK_DIR
    setup(workdir / "autocut.log", verbose)
    log.info("autocut — project %s", project_dir)
    cfg = config_mod.load(config_path or project_dir / "config.yaml")
    require_tools()

    banner("1. Scan")
    project = scan(project_dir, cfg)
    takes = group_takes(project.audio, cfg["audio_mode"])
    project.takes = takes
    if len(takes) > 1:
        log.info("Clean audio: %d separate takes (not simultaneous tracks)", len(takes))
    if until == "scan":
        return EXIT_OK
    if until == "check":
        code = audiocheck.run_check(project.audio, workdir, workdir / "output")
        if cfg["check"]["video"]:
            try:
                mediacheck.run_media_check(project, workdir, workdir / "output", float(cfg["check"]["sample_every"]))
            except Exception as e:  # noqa: BLE001 — the audio check result still stands
                log.warning("picture check failed: %s", e)
        return code

    rate = int(cfg["sync"]["analysis_rate"])
    banner("2-3. Sync: " + {"audio": "camera samples against the clean audio",
                             "timecode": "by timecode",
                             "timecode+audio": "camera samples, checked against timecode"}[cfg["sync"]["method"]])
    syncs = place(project, takes, cfg)
    ref = build_reference_takes(takes, workdir, rate, cfg.get("audio_channel"))
    report_sync(project, syncs, ref.duration)

    t0 = parse_time(start, project.rate) if start else 0.0
    if t0 >= ref.duration:
        log.error("--start %s is past the end of the clean audio (%s)", fmt_seconds(t0),
                  fmt_seconds(ref.duration))
        return EXIT_ERROR
    t1 = min(ref.duration, t0 + parse_time(duration, project.rate)) if duration else ref.duration
    window = (t0, t1)
    is_test = t0 > 0.01 or t1 < ref.duration - 0.01
    log.info("Working range: %s -> %s (%s)%s", fmt_seconds(t0), fmt_seconds(t1),
             fmt_seconds(t1 - t0), "  [TEST SEGMENT]" if is_test else "  [FULL]")

    out_dir = workdir / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    write_sync_csv(out_dir / "sync_report.csv", syncs)
    log.info("Sync report: %s", out_dir / "sync_report.csv")
    lows = [r for r in syncs.values() if r.low]
    if until == "sync":
        write_synced(project, syncs, window, is_test, cfg, out_dir)
        return EXIT_LOW_SYNC if lows else EXIT_OK

    dcfg = cfg["diarization"]
    segs = find_speakers(takes, ref, window, dcfg, cfg.get("audio_channel"), workdir, rttm, diarize_full)
    cams = list(project.cameras)
    suggested = {}
    unmapped = [s for s, t in speaker_stats(segs).items()
                if s not in cfg["speakers"] and t >= float(dcfg["min_speaker_seconds"])]
    if unmapped and len(cams) > 1:
        banner("4b. Suggesting each speaker's camera (from the pictures)")
        try:
            suggested = automap.suggest(project, syncs, segs, workdir)
        except Exception as e:  # noqa: BLE001 — a suggestion must never stop the analysis
            log.warning("camera suggestions skipped: %s", e)
    code = check_speakers(segs, cams, cfg, workdir, ref.wav16k, project.rate, suggested)
    if code == EXIT_NEED_MAPPING and lows:
        log.warning("(Also: %d clip(s) have LOW sync confidence — see above.)", len(lows))
    if code is not None:
        if until == "run" and not is_test:
            # a full run (or an overnight queue) stopped for the speaker cameras: do the slow,
            # mapping-free steps now (both cached), so the cut after the mapping is quick
            heavy_steps(project, syncs, ref, window, cfg, workdir, out_dir, segs)
        return code
    if until == "diarize":
        return EXIT_OK

    if lows:
        # never blocks the cut: weak / unmatched clips (a promo, a wrong card) are left out
        names = ", ".join(r.rel for r in lows)
        if allow_low_confidence:
            log.warning("%d clip(s) with weak sync are on their camera tracks with a red label "
                        "(LOW-SYNC) and are NOT used in the cut: %s", len(lows), names)
        else:
            log.warning("%d clip(s) could not be synced and are left out of the cut: %s", len(lows), names)
        log.warning("To use one: type its start (seconds into the clean audio) in the sync table "
                    "(sync.overrides).")

    media, sentences = heavy_steps(project, syncs, ref, window, cfg, workdir, out_dir, segs,
                                   video=not is_test)

    banner("5. Cut")
    tl = Timeline(project, syncs, window, use_low=allow_low_confidence)
    speaker_cam = speaker_cameras(cfg["speakers"], project.long_camera)
    cut_cams, cut_long, speaker_cam, coverage = restrict_cameras(
        cfg["cut"].get("cameras"), cams, project.long_camera, speaker_cam, tl.coverage)
    quiet = silence_frames(ref.x, ref.rate, window, project.rate)
    shots = plan_cuts(clip_segments(segs, t0, t1), window, project.rate, speaker_cam, cut_cams,
                      cut_long, coverage, cfg["cut"], quiet)
    summarize(shots, project.rate)

    cc = cfg["cut"]
    tm = silence_map(tl.n, segs, window, project.rate, quiet, cc)

    banner("6. Output")
    suffix = ""
    if is_test:
        suffix = _test_suffix(t0, t1)
    if cc["remove_silence"]:
        suffix += "_tight"
    layered = bool(cfg["output"]["layered"])
    if layered:
        suffix += "_layers"
    xml_p = out_dir / f"roughcut{suffix}.xml"
    csv_p = out_dir / f"cuts{suffix}.csv"
    name = cfg["output"]["sequence_name"] + (
        _test_name(t0, t1) if is_test else " FULL") + (
        " no-silence" if cc["remove_silence"] else "") + (" layers" if layered else "") + time.strftime(" %H.%M")  # tells re-imports apart
    prepare_split(project, cfg)
    tsuffix = (_test_suffix(t0, t1) if is_test else "") + ("_tight" if cc["remove_silence"] else "")
    markers, n_topics = transcript_outputs(sentences, window, project.rate, tm, cfg, out_dir, tsuffix,
                                           project.rate.frames(t0), speaker_names(cfg, project.long_camera))
    markers += media_markers(media, window, project.rate, tm)
    xmeml.write(xml_p, project, tl, shots, cfg, name, tm, markers)
    write_cuts_csv(csv_p, shots, tl, project.rate, tm)
    write_person_multicams(project, syncs, window, cfg, out_dir, _test_suffix(t0, t1) if is_test else "")
    xmeml.write_multicam(out_dir / f"multicam_ALL{_test_suffix(t0, t1) if is_test else ''}.xml", project,
                         Timeline(project, syncs, window, use_low=False), cfg,
                         "autocut multicam" + (_test_name(t0, t1) if is_test else "") + time.strftime(" %H.%M"))
    summary = dict(breakdown(shots, project.rate), full=not is_test, sequence=name, xml=xml_p.name,
                   length=round(tm.total / project.rate.float, 1),
                   removed=round(tm.removed / project.rate.float, 1),
                   transcript=sentences is not None, topics=n_topics,
                   picture_problems=sum(len(c["issues"]) for c in (media or {}).get("cameras", [])))
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    log.info("Premiere XML: %s", xml_p)
    log.info("Cut list:     %s", csv_p)
    log.info("Log:          %s", workdir / "autocut.log")
    log.info("In Premiere: File > Import > %s", xml_p.name)
    return EXIT_OK
