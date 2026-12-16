import os
import shutil
import subprocess

import numpy as np
import pytest

from nsmbudx_music import banks, edit, fwav, info, render, seq
from nsmbudx_music import formats as F
from nsmbudx_music.bfsar import Bfsar

BFSAR = os.environ.get("NSMBUDX_BFSAR")
needs_archive = pytest.mark.skipif(not BFSAR or not os.path.exists(BFSAR), reason="NSMBUDX_BFSAR not set")


@pytest.fixture(scope="module")
def bf():
    return Bfsar(BFSAR)


def test_assembler_round_trip_and_errors():
    text = "Start:\n    timebase 96\n    tempo 120\n.L0:\n    cn4 127, 48\n    volume_r 100, 120\n" \
           "    setvar 0, 3\n    if jump .L0\n    wait_v 2\n    pan_t 64, 12\n    fin\n"
    data, labels = seq.assemble(text)
    assert labels == {"Start": 0}
    again = seq.Listing(data, labels).text
    assert seq.assemble(again)[0] == data
    with pytest.raises(seq.AsmError) as e:
        seq.assemble("    jump nowhere\n")
    assert e.value.line == 1


def test_envelope_shape():
    flat = render.adshr_curve({"attack": 127, "decay": 127, "sustain": 127, "hold": 0, "release": 100}, 100, 400)
    assert flat[50] == pytest.approx(1.0) and flat[399] < flat[150] < flat[100]
    # attack 90 takes ~117 ms, decay 100 then falls 0.046 dB/ms to the sustain level by ~380 ms
    soft = render.adshr_curve({"attack": 90, "decay": 100, "sustain": 64, "hold": 0, "release": 127}, 590, 700)
    assert soft[1] < 0.1 < soft[60] and soft[580] == pytest.approx(10 ** (40 * np.log10(64 / 127) / 20), rel=1e-3)
    assert soft[600] < 1e-3


@needs_archive
def test_every_sequence_rebuilds_from_text(bf):
    for fid in sorted({s.file_id for s in bf.sounds if s.kind == "SEQ"}):
        blob = bf.file_bytes(fid)
        assert seq.compile_text(seq.disassemble(blob).text, blob) == blob, fid


@needs_archive
def test_banks_and_fields(bf):
    regions = sum(len(k["velocity"]) for b in bf.banks for inst in banks.Bank(bf.file_bytes(b["file"])).instruments
                  if inst for k in inst["keys"])
    assert regions == 2557
    ed = edit.Editor(bf)
    for k, name in enumerate(info.SECTION_NAMES):
        for i in range(len(ed.sections[k])):
            info.fields(ed, name, i)
    info.set_field(ed, "sound", 0, "volume", 77)
    assert Bfsar(ed.build()).sounds[0].volume == 77


@needs_archive
def test_course_music_renders_with_its_loop(bf):
    s = next(s for s in bf.sounds if s.label == "STRM_BGM_CHIJOU")
    r = render.render(bf, s)
    assert sorted(r.tracks) == [0, 1, 2, 3]
    assert r.loop[0] == pytest.approx(4.36, abs=0.02) and r.loop[1] == pytest.approx(45.82, abs=0.02)
    assert any(v[2] == 0 for v in r.vars) and any(v[2] == 1 for v in r.vars)


@needs_archive
def test_yoshi_layer(bf):
    song = fwav.Wave.from_pcm(np.zeros((14 * 300, 2), np.int16), 48000, 0, workers=1).build()
    added = Bfsar(edit.add_music(bf, "CUSTOM_BGM_05", song, bpm=100, yoshi=song))
    s = added.sounds[-1]
    assert s.detail["track_flags"] == 0b111
    assert s.options[31] == 100 | edit.SONG_YOSHI      # BPM low, song flags for the sprite high
    assert edit.custom_music(added)[0][6] == song
    starts = [c.target for c in seq.disassemble(added.file_bytes(s.file_id)).code.values() if c.op == 0x88]
    assert len(starts) == 2
    with pytest.raises(ValueError):
        short = fwav.Wave.from_pcm(np.zeros((14 * 100, 2), np.int16), 48000, 0, workers=1).build()
        edit.add_music(bf, "CUSTOM_BGM_05", song, bpm=100, yoshi=short)


NODE = shutil.which("node") or next((p for p in (r"C:\Program Files\nodejs\node.exe",) if os.path.exists(p)), None)


@pytest.mark.skipif(not NODE, reason="Node.js not installed")
def test_studio_script_parses():
    app = os.path.join(os.path.dirname(__file__), "..", "nsmbudx_music", "studio", "static", "app.js")
    r = subprocess.run([NODE, "--check", app], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@needs_archive
def test_beat_tracks_rewrite_exactly(bf):
    from nsmbudx_music import beat
    for label in ("STRM_BGM_CHIJOU", "STRM_BGM_OBAKE", "STRM_BGM_TORIDE"):
        s = next(x for x in bf.sounds if x.label == label)
        b = beat.read_beat(bf, s)
        new = beat.write_beat(bf.file_bytes(s.file_id), s.detail["seq_opts"][0], b["tempo"], b["timebase"],
                              b["events"], *b["loop"])
        r = render.Sequencer(bf).run(F.fseq_data(new), s.detail["seq_opts"][0], s.detail["banks"], 900,
                                     s.detail["track_flags"], synth=False, beat_loop=True)
        got = [(t, v, x) for t, (_, tr, v, x) in zip(r.var_ticks, r.vars) if tr == 0 and t < r.loop_ticks[1]]
        assert got == b["events"] and r.loop_ticks == b["loop"], label


def test_wave_loop_moves_without_reencoding():
    from nsmbudx_music import beat
    t = np.arange(14 * 400)
    pcm = (np.stack([np.sin(t / 9.0), np.cos(t / 13.0)], 1) * 12000).astype(np.int16)
    w = fwav.Wave.from_pcm(pcm, 32000, 0, workers=1).build()
    moved, start = beat.set_wave_loop(w, 14 * 100 + 3, 14 * 350)
    assert start == 14 * 100
    again = fwav.Wave.parse(moved)
    ref = fwav.Wave.parse(fwav.Wave.from_pcm(pcm[:14 * 350], 32000, 14 * 100, workers=1).build())
    assert again.samples == 14 * 350 and again.loop_start == 14 * 100
    dec = again.pcm()
    for c, ch in enumerate(again.channels):
        assert (ch["lyn1"], ch["lyn2"]) == (int(dec[start - 1, c]), int(dec[start - 2, c]))
        assert ch["lps"] == ref.channels[c]["data"][start // 14 * 8] or ch["lps"] == ch["data"][start // 14 * 8]


@needs_archive
def test_layers_keep_the_beat(bf):
    from nsmbudx_music import beat
    song = fwav.Wave.from_pcm(np.zeros((14 * 3000, 2), np.int16), 48000, 0, workers=1).build()
    a = Bfsar(edit.add_music(bf, "CUSTOM_BGM_06", song, bpm=100, bahs=[(0.2, 3), (0.5, 1)]))
    before = beat.read_beat(a, a.sounds[-1])
    b = Bfsar(edit.set_custom_layer(a, "CUSTOM_BGM_06", "yoshi", song))
    after = beat.read_beat(b, b.sounds[-1])
    assert after["events"] == before["events"] and after["loop"] == before["loop"]
    assert [l["track"] for l in beat.layer_tracks(b, b.sounds[-1])] == [1, 2]
    c = Bfsar(edit.set_custom_layer(b, "CUSTOM_BGM_06", "yoshi", None))
    assert [l["track"] for l in beat.layer_tracks(c, c.sounds[-1])] == [1]


def test_same_request_runs_once():
    import threading, time
    from nsmbudx_music.studio import server
    calls, out = [], []

    def slow():
        calls.append(1)
        time.sleep(0.3)
        return len(calls)

    ts = [threading.Thread(target=lambda: out.append(server._single_flight(("POST", "/x", "", "{}"), slow)))
          for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert calls == [1] and out == [1, 1, 1, 1]
    assert server._single_flight(("POST", "/x", "", "{}"), slow) == 2   # runs again once finished

    gate = threading.Event()
    server.REQUEST.key = ("GET", "/api/course", '{"index": "1"}', "{}")
    try:
        a = server.start_job("one", lambda job: gate.wait(5))
        b = server.start_job("one", lambda job: gate.wait(5))
    finally:
        server.REQUEST.key = None
        gate.set()
    assert a["id"] == b["id"]


@needs_archive
def test_any_sound_exports_and_its_waves_are_known(tmp_path):
    from nsmbudx_music.audio import read_wav
    from nsmbudx_music.studio import server
    server.PROJECT.load(open(BFSAR, "rb").read(), BFSAR)
    sounds = server.PROJECT.bf.sounds
    wsd = next(i for i, s in enumerate(sounds) if s.label == "SE_VOC_YS_GOKUN")
    sfx = next(i for i, s in enumerate(sounds) if s.kind == "SEQ" and s.label.startswith("SE_"))
    for i in (wsd, sfx):
        _, res = server.PROJECT.render_sound(i)
        assert res.waves, sounds[i].label
        users = server.PROJECT.wave_users()
        assert all(sounds[i].label in users[k] for k in res.waves)
        out = tmp_path / f"{i}.wav"
        r = server.export_sound(i, str(out))
        pcm, rate, _ = read_wav(str(out))
        assert rate == res.rate and abs(len(pcm) / rate - r["seconds"]) < 1e-3 and np.abs(pcm).max() > 0


@needs_archive
def test_replaced_wave_keeps_the_files_pitch(tmp_path):
    from nsmbudx_music.audio import write_wav
    from nsmbudx_music.studio import server
    server.PROJECT.load(open(BFSAR, "rb").read(), BFSAR)
    wav = tmp_path / "new.wav"
    write_wav(str(wav), (np.sin(np.arange(22050) * 0.05) * 8000).astype(np.int16)[:, None], 22050)
    server.REQUEST.key = None
    job = server.api_wave_replace({}, {"warc": 0, "wave": 0, "path": str(wav), "pitch": 1.5})
    import time
    while server.JOBS[job["id"]].state == "running":
        time.sleep(0.05)
    assert server.JOBS[job["id"]].state == "done", server.JOBS[job["id"]].error
    blob = server.PROJECT.ed.files[server.PROJECT.bf.wavearcs[0]["file"]]
    assert F.fwav_info(fwav.fwar_waves(blob)[0])["rate"] == 14700


@needs_archive
def test_loudness_follows_the_volume():
    from nsmbudx_music.studio import server
    server.PROJECT.load(open(BFSAR, "rb").read(), BFSAR)
    ref = server._reference_loudness()
    i = next(i for i, s in enumerate(server.PROJECT.bf.sounds) if s.label == server.LOUDNESS_REFERENCE)
    assert ref is not None and -40 < ref < 0
    vol = server.PROJECT.bf.sounds[i].volume
    info.set_field(server.PROJECT.ed, "sound", i, "volume", vol * 2)
    server.PROJECT.changed()
    server.PROJECT.sync()
    assert abs(server._loudness(i) - (ref + 6.0)) < 0.2
