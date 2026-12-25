import os
import tempfile

import numpy as np

from nsmbudx_music import bulk, fwav
from nsmbudx_music import formats as F
from nsmbudx_music.audio import read_wav, write_wav


class _FakeBfsar:
    """Minimal in-memory Bfsar stub for unit-testing bulk export & replace without a game dump."""

    def __init__(self, fwar_blobs):
        self.sounds = []
        self.banks = []
        self.strings = []
        self._files = list(fwar_blobs)
        self.wavearcs = [
            {"id": 0x05000000 | i, "label": f"WARC_TEST_{i}", "file": i, "wave_count": len(fwav.fwar_waves(b))}
            for i, b in enumerate(fwar_blobs)
        ]

    def file_bytes(self, fid):
        return self._files[fid]


class _FakeEditor:
    def __init__(self, bf):
        self.files = list(bf._files)


def _tone_fwav(rate=32000, samples=14 * 40, loop_start=0, freq=0.05):
    pcm = (np.sin(np.arange(samples) * freq) * 10000).astype(np.int16)[:, None]
    return fwav.Wave.from_pcm(pcm, rate, loop_start, workers=1).build()


def test_bulk_export_and_replace_wavearc_roundtrip():
    with tempfile.TemporaryDirectory() as tmp:
        w0 = _tone_fwav(32000, 14 * 40, loop_start=14 * 10, freq=0.04)
        w1 = _tone_fwav(24000, 14 * 30, loop_start=None, freq=0.07)
        bf = _FakeBfsar([fwav.build_fwar([w0, w1])])
        ed = _FakeEditor(bf)

        out_dir = os.path.join(tmp, "exported")
        exp = bulk.export_wavearc(bf, 0, out_dir, fmt="both")
        assert exp["exported"] == 2 and not exp["errors"]
        assert os.path.isfile(os.path.join(out_dir, "WARC_TEST_0_000.wav"))
        assert os.path.isfile(os.path.join(out_dir, "WARC_TEST_0_000.bfwav"))
        assert os.path.isfile(os.path.join(out_dir, "WARC_TEST_0_001.wav"))

        # Create replacement WAVs in a new folder
        imp_dir = os.path.join(tmp, "import")
        os.makedirs(imp_dir)
        new_pcm = (np.cos(np.arange(14 * 50) * 0.08) * 12000).astype(np.int16)[:, None]
        write_wav(os.path.join(imp_dir, "WARC_TEST_0_000.wav"), new_pcm, 44100)  # no smpl -> keeps old loop
        write_wav(os.path.join(imp_dir, "001.wav"), new_pcm, 22050)
        write_wav(os.path.join(imp_dir, "009.wav"), new_pcm, 22050)             # out of range
        write_wav(os.path.join(imp_dir, "random_note.wav"), new_pcm, 22050)     # no wave number

        plan = bulk.scan_replace(bf, imp_dir, warc_index=0)
        assert len(plan["matched"]) == 2
        assert len(plan["unmatched"]) == 2

        res = bulk.apply_replace(bf, ed, plan["matched"], keep_loop=True)
        assert res["replaced"] == 2 and res["wavearcs"] == 1 and not res["errors"]

        rebuilt = fwav.fwar_waves(ed.files[0])
        info0, info1 = F.fwav_info(rebuilt[0]), F.fwav_info(rebuilt[1])
        assert info0["rate"] == 44100 and info0["loop"] is True
        assert info1["rate"] == 22050 and info1["loop"] is False


def test_bulk_scan_whole_archive_and_pitch_adjust():
    with tempfile.TemporaryDirectory() as tmp:
        w0 = _tone_fwav(32000, 14 * 30, loop_start=None)
        bf = _FakeBfsar([fwav.build_fwar([w0])])
        ed = _FakeEditor(bf)

        sub = os.path.join(tmp, "WARC_TEST_0")
        os.makedirs(sub)
        pcm = (np.sin(np.arange(14 * 20) * 0.06) * 9000).astype(np.int16)[:, None]
        write_wav(os.path.join(sub, "000.wav"), pcm, 30000)
        write_wav(os.path.join(tmp, "CUSTOM_BGM_07.wav"), pcm, 48000)
        write_wav(os.path.join(tmp, "unmatched_file.wav"), pcm, 48000)

        plan = bulk.scan_replace(bf, tmp, warc_index=None, recursive=True)
        actions = {m["file"]: m["action"] for m in plan["matched"]}
        assert actions[os.path.join("WARC_TEST_0", "000.wav")] == "replace_wave"
        assert actions["CUSTOM_BGM_07.wav"] == "add_custom"
        assert len(plan["unmatched"]) == 1

        # Test pitch preservation on replace_wave
        item = next(m for m in plan["matched"] if m["action"] == "replace_wave")
        item["pitch"] = 1.5
        item["semitones"] = 7.02
        res = bulk.apply_replace(bf, ed, [item], keep_pitch=True)
        assert res["replaced"] == 1 and not res["errors"]
        assert F.fwav_info(fwav.fwar_waves(ed.files[0])[0])["rate"] == 20000


def test_bulk_scan_add_music_pairing():
    with tempfile.TemporaryDirectory() as tmp:
        bf = _FakeBfsar([])
        pcm = np.zeros((14 * 20, 2), np.int16)
        for name in ("castle.wav", "castle_yoshi.wav", "castle_fast.wav", "CUSTOM_BGM_12.wav", "overworld.wav"):
            write_wav(os.path.join(tmp, name), pcm, 48000)

        plan = bulk.scan_add_music(bf, tmp)
        by_file = {it["file"]: it for it in plan["items"]}
        assert "castle_yoshi.wav" not in by_file
        assert by_file["castle.wav"]["yoshiFile"] == "castle_yoshi.wav"
        assert by_file["castle_fast.wav"]["slot"] == by_file["castle.wav"]["slot"]
        assert by_file["castle_fast.wav"]["fast"] is True
        assert by_file["CUSTOM_BGM_12.wav"]["slot"] == 12
        assert by_file["overworld.wav"]["slot"] != by_file["castle.wav"]["slot"]
