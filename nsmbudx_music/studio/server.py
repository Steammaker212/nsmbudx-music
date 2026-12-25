"""nsmbudx-music Studio: a local web app for the sound archive.

The server holds the open archive (an edit.Editor plus a parsed Bfsar of its last
build), renders sounds, and serves the page in static/. It listens on 127.0.0.1 only
and every API call must carry the session token from the page URL.
"""
import json
import mimetypes
import os
import secrets
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np

from .. import __version__, banks, beat, bulk, edit, fwav, info, render, seq
from .. import formats as F
from ..audio import estimate_beat, match_length, pcm_to_fwav, read_wav, write_wav
from ..bfsar import Bfsar
from ..cli import COURSE_NAMES, course_id
from . import dialogs

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
VANILLA_SIZE = 354262944

GROUP_LOAD_FLAGS = {1: "sequence", 2: "wave sound set", 4: "bank", 8: "wave archive"}


class Job:
    def __init__(self, title, key=None):
        self.id, self.title, self.key = uuid.uuid4().hex[:12], title, key
        self.state, self.log, self.result, self.error, self.started = "running", [], None, None, time.time()

    def json(self):
        return {"id": self.id, "title": self.title, "state": self.state, "log": self.log[-8:],
                "result": self.result, "error": self.error, "seconds": round(time.time() - self.started, 1)}


class Project:
    """The open archive."""

    def __init__(self):
        self.path, self.bf, self.ed, self.waves = None, None, None, None
        self.stale, self.dirty, self.version = False, False, 0
        self.lock = threading.RLock()
        self.renders, self.local_files = {}, set()
        self.reference = None     # loudness of LOUDNESS_REFERENCE, dB

    # --- state ---------------------------------------------------------------
    def load(self, data, path):
        with self.lock:
            self.bf = Bfsar(data)
            self.ed = edit.Editor(self.bf)
            self.waves = render.Waves(self.bf)
            self.path, self.stale, self.renders = path, False, {}
            self.reference = None
            self.version += 1

    def changed(self):
        with self.lock:
            self.stale, self.dirty = True, True
            self.version += 1
            self.renders = {}

    def sync(self):
        """Rebuild the archive after edits so reads and playback see them."""
        with self.lock:
            if self.stale:
                path, dirty = self.path, self.dirty
                self.load(self.ed.build(), path)
                self.dirty = dirty

    def require(self):
        if self.bf is None:
            raise ApiError("no archive is open")

    # --- views ---------------------------------------------------------------
    def summary(self):
        if self.bf is None:
            return {"open": False, "version": __version__}
        bf = self.bf
        added = edit.custom_music(bf)
        return {
            "open": True, "version": __version__, "path": self.path, "size": len(bf.data),
            "dirty": self.dirty, "stale": self.stale,
            "vanilla": len(bf.sounds) >= edit.VANILLA[edit.SOUND],
            "counts": {"sound": len(bf.sounds), "soundset": len(bf.soundsets), "bank": len(bf.banks),
                       "wavearc": len(bf.wavearcs), "group": len(bf.groups), "player": len(bf.players),
                       "file": len(bf.files)},
            "custom": [{"label": m[0], "bpm": m[2], "volume": m[3], "offset": round(m[4], 3),
                        "yoshi": m[6] is not None, "handBahs": bool(m[7] & edit.SONG_BAHS),
                        "sprite": sprite_settings(m[0], m[6] is not None), "seconds": round(F.fwav_info(m[1])["samples"] /
                                                                    F.fwav_info(m[1])["rate"], 1)}
                       for m in added],
            "growth": len(bf.data) - VANILLA_SIZE,
        }

    def tree(self):
        bf = self.bf
        items = []
        for i, s in enumerate(bf.sounds):
            cid, fast = course_id(s.label)
            items.append({"s": "sound", "i": i, "id": s.id, "l": s.label, "k": s.kind,
                          "c": (COURSE_NAMES.get(edit_course(cid), "") + (" (hurry)" if fast else "")) if cid else "",
                          "m": 1 if ("_BGM_" in s.label or s.label.startswith("CUSTOM_BGM")) else 0,
                          "x": 1 if i >= edit.VANILLA[edit.SOUND] else 0})
        for i, ss in enumerate(bf.soundsets):
            items.append({"s": "soundset", "i": i, "id": ss["id"], "l": ss["label"] or f"SOUNDSET {i}",
                          "k": f"{ss['end'] - ss['start'] + 1} sounds"})
        for i, b in enumerate(bf.banks):
            items.append({"s": "bank", "i": i, "id": b["id"], "l": b["label"] or f"BANK {i}", "k": f"file {b['file']}"})
        for i, w in enumerate(bf.wavearcs):
            items.append({"s": "wavearc", "i": i, "id": w["id"], "l": w["label"] or f"WARC {i}",
                          "k": f"{w['wave_count'] or '?'} waves"})
        for i, g in enumerate(bf.groups):
            items.append({"s": "group", "i": i, "id": g["id"], "l": g["label"] or f"GROUP {i}", "k": f"file {g['file']}"})
        for i, p in enumerate(bf.players):
            items.append({"s": "player", "i": i, "id": p["id"], "l": p["label"] or f"PLAYER {i}", "k": f"max {p['max']}"})
        users = self.file_users()
        for i, f in enumerate(bf.files):
            blob_kind = (bf.data[f["offset"]:f["offset"] + 4].decode("ascii", "replace")
                         if f.get("offset") is not None else "ext")
            items.append({"s": "file", "i": i, "id": i, "l": f"File {i}: {users.get(i, '')}".rstrip(": "),
                          "k": blob_kind})
        return items

    def wave_users(self):
        """{(wave archive index, wave): [labels of the sounds that can play it]}: a wave
        sound plays its one wave, a sequence any wave of its banks."""
        with self.lock:
            if getattr(self, "_wave_users", (None,))[0] == self.version:
                return self._wave_users[1]
            bf, out = self.bf, {}
            bank_waves = [F.fbnk_waves(bf.file_bytes(b["file"])) for b in bf.banks]
            for s in bf.sounds:
                if s.kind == "WSD":
                    ws = F.fwsd_sound_waves(bf.file_bytes(s.file_id), s.detail["index"])
                elif s.kind == "SEQ":
                    ws = [w for b in s.detail["banks"] if b >> 24 == 3 and (b & 0xFFFFFF) < len(bank_waves)
                          for w in bank_waves[b & 0xFFFFFF]]
                else:
                    continue
                for warc, k in {(w & 0xFFFFFF, k) for w, k in ws}:
                    out.setdefault((warc, k), []).append(s.label)
            self._wave_users = (self.version, out)
            return out

    def file_users(self):
        bf, out = self.bf, {}
        for s in bf.sounds:
            out.setdefault(s.file_id, s.label)
        for b in bf.banks:
            out.setdefault(b["file"], b["label"])
        for w in bf.wavearcs:
            out.setdefault(w["file"], w["label"] or f"WARC {w['id'] & 0xFFFFFF}")
        for g in bf.groups:
            out.setdefault(g["file"], g["label"])
        return out

    def label_of(self, item_id):
        bf = self.bf
        kind, i = item_id >> 24, item_id & 0xFFFFFF
        try:
            if kind == 1:
                return bf.sounds[i].label
            if kind == 2:
                return bf.soundsets[i]["label"]
            if kind == 3:
                return bf.banks[i]["label"]
            if kind == 4:
                return bf.players[i]["label"]
            if kind == 5:
                return bf.wavearcs[i]["label"] or f"WARC {i}"
            if kind == 6:
                return bf.groups[i]["label"]
        except IndexError:
            return None
        return None

    def item(self, section, index):
        bf = self.bf
        fl = [f.json() for f in info.fields(self.ed, section, index)]
        for f in fl:
            if f.get("ref") and isinstance(f["value"], int):
                f["refLabel"] = (self.file_users().get(f["value"]) if f["ref"] == "file"
                                 else self.label_of(f["value"]))
        out = {"section": section, "index": index, "fields": fl, "tabs": ["properties"]}
        if section == "sound":
            s = bf.sounds[index]
            out.update(label=s.label, kind=s.kind, id=s.id, file=s.file_id,
                       custom=index >= edit.VANILLA[edit.SOUND])
            if s.kind in ("SEQ", "WSD"):
                out["tabs"] = ["player", "properties"]
            if s.kind == "SEQ":
                out["tabs"].append("sequence")
                out["banks"] = [{"id": b, "label": self.label_of(b), "index": b & 0xFFFFFF}
                                for b in s.detail["banks"]]
                out["startOffset"] = s.detail["seq_opts"].get(0, 0)
                out["trackFlags"] = s.detail["track_flags"]
            cid, fast = course_id(s.label)
            out["course"] = bool(cid) or s.label.startswith("CUSTOM_BGM")
        elif section == "bank":
            out.update(label=bf.banks[index]["label"], tabs=["bank", "properties"])
        elif section == "wavearc":
            out.update(label=bf.wavearcs[index]["label"] or f"WARC {index}", tabs=["waves", "properties"])
        elif section == "group":
            out.update(label=bf.groups[index]["label"], tabs=["group", "properties"])
        elif section == "soundset":
            out.update(label=bf.soundsets[index]["label"])
        elif section == "player":
            out.update(label=bf.players[index]["label"])
        elif section == "file":
            f = bf.files[index]
            magic = bf.data[f["offset"]:f["offset"] + 4] if f.get("offset") is not None else b""
            out.update(label=f"File {index}", magic=magic.decode("ascii", "replace"))
            out["tabs"] = (["sequence"] if magic == b"FSEQ" else []) + ["properties", "hex"]
        return out

    # --- rendering -----------------------------------------------------------
    def render_sound(self, index):
        key = ("sound", index, self.version)
        if key not in self.renders:
            s = self.bf.sounds[index]
            res = render.render(self.bf, s, self.waves)
            self.renders[key] = res
        return key, self.renders[key]

    def render_meta(self, key, res, extra=None):
        token = "-".join(str(k) for k in key)
        self.renders[token] = res
        steps = res.steps[:200000]
        meta = {
            "token": token, "rate": res.rate, "length": res.length,
            "loop": res.loop, "tracks": sorted(res.tracks),
            "notes": [[round(t, 4), tr, k, v, round(d or 0, 4)] for t, tr, k, v, d in res.notes[:20000]],
            "vars": [[round(t, 4), tr, var, val] for t, tr, var, val in res.vars[:50000]],
            "steps": [[round(t, 4), tr, off] for t, tr, off in steps],
            "tempo": res.tempo[:2000],
            "peaks": {str(t): peaks(b) for t, b in res.tracks.items()},
        }
        if extra:
            meta.update(extra)
        return meta


def sprite_settings(label, yoshi):
    """How to place the Custom Music sprite (785) for an added song."""
    slot = label[len("CUSTOM_BGM_"):len("CUSTOM_BGM_") + 2]
    if not slot.isdigit() or label.endswith("_FAST"):
        return None
    keep = 2 if yoshi else 0
    return {"slot": int(slot), "nybbles56": f"{int(slot):02X}", "keep": keep,
            "settings1": f"{(int(slot) << 24) | (keep << 20):08X}"}


def edit_course(cid):
    from ..cli import COURSE_BGM
    return COURSE_BGM[cid] if cid is not None and cid < len(COURSE_BGM) else None


def peaks(pcm, n=1600):
    if len(pcm) == 0:
        return []
    mono = np.abs(pcm).max(axis=1)
    step = max(1, len(mono) // n)
    m = mono[:step * (len(mono) // step)].reshape(-1, step).max(axis=1)
    return [round(float(x), 3) for x in m]


class ApiError(Exception):
    pass


PROJECT = Project()
JOBS = {}
JOBS_LOCK = threading.Lock()
REQUEST = threading.local()     # .key: the request being handled (see Handler.handle_one)


def start_job(title, fn):
    """Run `fn(job)` in the background. The same request while its job still runs gets
    that job back instead of a second one."""
    key = getattr(REQUEST, "key", None)
    with JOBS_LOCK:
        running = next((j for j in JOBS.values() if key and j.key == key and j.state == "running"), None)
        if running:
            return running.json()
        job = Job(title, key)
        JOBS[job.id] = job

    def run():
        try:
            job.result = fn(job)
            job.state = "done"
        except Exception as e:      # reported to the page
            job.error = str(e) or type(e).__name__
            job.log.append(traceback.format_exc().splitlines()[-1])
            job.state = "error"
    threading.Thread(target=run, daemon=True).start()
    return job.json()


# --- API ---------------------------------------------------------------------
RECENT = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "nsmbudx-music", "recent.json")


def recent_files():
    try:
        with open(RECENT, encoding="utf-8") as f:
            return [p for p in json.load(f) if isinstance(p, str)][:8]
    except (OSError, ValueError):
        return []


def remember(path):
    paths = [path] + [p for p in recent_files() if os.path.normcase(p) != os.path.normcase(path)]
    try:
        os.makedirs(os.path.dirname(RECENT), exist_ok=True)
        with open(RECENT, "w", encoding="utf-8") as f:
            json.dump(paths[:8], f)
    except OSError:
        pass


def api_recent(q, body):
    return [{"path": p, "exists": os.path.isfile(p)} for p in recent_files()]


def api_open(q, body):
    path = (body.get("path") or "").strip().strip('"') or dialogs.open_file("bfsar", "Open Sound.bfsar")
    if not path:
        return {"cancelled": True}
    path = os.path.abspath(os.path.expandvars(path))
    if os.path.isdir(path):
        for sub in ("Sound.bfsar", os.path.join("Sound", "Sound.bfsar"), os.path.join("romfs", "Sound", "Sound.bfsar")):
            if os.path.isfile(os.path.join(path, sub)):
                path = os.path.join(path, sub)
                break
    if not os.path.isfile(path):
        raise ApiError(f"{path} does not exist")

    def work(job):
        job.log.append(f"reading {os.path.basename(path)}")
        with open(path, "rb") as f:
            data = f.read()
        if data[:4] != b"FSAR":
            raise ApiError("not a sound archive (FSAR)")
        PROJECT.load(data, path)
        PROJECT.dirty = False
        remember(path)
        return PROJECT.summary()
    return start_job("Opening archive", work)


def api_save(q, body):
    PROJECT.require()
    path = body.get("path")
    if body.get("ask") or not path:
        path = dialogs.save_file("bfsar", "Save sound archive as", PROJECT.path)
    if not path:
        return {"cancelled": True}

    def work(job):
        job.log.append("building")
        PROJECT.sync()
        data = PROJECT.bf.data
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
        PROJECT.path, PROJECT.dirty = path, False
        return {"path": path, "size": len(data)}
    return start_job("Saving", work)


def api_item(q, body):
    PROJECT.require()
    return PROJECT.item(q["section"], int(q["index"]))


def api_field(q, body):
    PROJECT.require()
    with PROJECT.lock:
        v = info.set_field(PROJECT.ed, body["section"] if body["section"] != "archive" else "archive",
                           int(body.get("index", 0)), body["key"], body["value"])
        PROJECT.changed()
    return {"value": v}


def api_archive(q, body):
    PROJECT.require()
    return {"fields": [f.json() for f in info.fields(PROJECT.ed, "archive", 0)], **PROJECT.summary()}


def api_render(q, body):
    PROJECT.require()
    index = int(q["index"])

    def work(job):
        PROJECT.sync()
        s = PROJECT.bf.sounds[index]
        job.log.append(f"rendering {s.label}")
        key, res = PROJECT.render_sound(index)
        extra = {"label": s.label, "kind": s.kind}
        if s.kind == "SEQ":
            extra["listingFile"] = s.file_id
            extra["bpm"] = s.options.get(31)
        return PROJECT.render_meta(key, res, extra)
    return start_job("Rendering", work)


def api_note(q, body):
    PROJECT.require()
    PROJECT.sync()
    bank = int(q["bank"])
    res = render.render_note(PROJECT.bf, 0x03000000 | bank, int(q["program"]), int(q["key"]),
                             int(q.get("velocity", 100)), float(q.get("seconds", 1.2)), PROJECT.waves)
    return ("audio/wav", render.to_wav(res.mix(), res.rate))


def api_audio(q, body):
    res = PROJECT.renders.get(q["token"])
    if res is None:
        raise ApiError("render expired: play again")
    t = q.get("track")
    if t is None or t == "mix":
        mute = {int(x) for x in q.get("mute", "").split(",") if x}
        pcm = res.mix(mute)
    else:
        pcm = res.tracks[int(t)]
    return ("audio/wav", render.to_wav(pcm, res.rate))


def api_seq(q, body):
    PROJECT.require()
    PROJECT.sync()
    fid = int(q["file"])
    blob = PROJECT.bf.file_bytes(fid)
    if blob is None or blob[:4] != b"FSEQ":
        raise ApiError("not a sequence file")
    lst = seq.disassemble(blob)
    users = [{"label": s.label, "index": i, "start": s.detail["seq_opts"].get(0, 0)}
             for i, s in enumerate(PROJECT.bf.sounds) if s.file_id == fid]
    return {"file": fid, "text": lst.text, "lines": len(lst.lines),
            "lineOf": {str(k): v for k, v in lst.line_of.items()}, "labels": lst.labels, "sounds": users}


def api_seq_compile(q, body):
    PROJECT.require()
    fid = int(body["file"])
    with PROJECT.lock:
        old = PROJECT.ed.files[fid]
        try:
            blob = seq.compile_text(body["text"], old)
        except seq.AsmError as e:
            return {"ok": False, "line": e.line, "error": str(e)}
        # the sounds that start in this file must still find their labels
        old_labels = F.fseq_labels(old)
        new_labels = F.fseq_labels(blob)
        moved = []
        for i, s in enumerate(PROJECT.bf.sounds):
            if s.file_id != fid:
                continue
            start = s.detail["seq_opts"].get(0, 0)
            name = next((n for n, o in old_labels.items() if o == start), None)
            if name and name in new_labels and new_labels[name] != start:
                info.set_field(PROJECT.ed, "sound", i, "start_offset", new_labels[name])
                moved.append(s.label)
        PROJECT.ed.files[fid] = blob
        PROJECT.changed()
    return {"ok": True, "size": len(blob), "moved": moved}


def api_bank(q, body):
    PROJECT.require()
    PROJECT.sync()
    index = int(q["index"])
    b = PROJECT.bf.banks[index]
    bank = banks.Bank(PROJECT.bf.file_bytes(b["file"]))
    waves = []
    for warc, wi in bank.waves:
        w = PROJECT.waves.get(warc, wi) if (warc >> 24) == 5 and (warc & 0xFFFFFF) < len(PROJECT.bf.wavearcs) else None
        waves.append({"warc": warc, "index": wi, "warcLabel": PROJECT.label_of(warc),
                      "seconds": round(w["samples"] / w["rate"], 2) if w else None,
                      "rate": w["rate"] if w else None, "loop": bool(w and w["loop"])})
    users = [s.label for s in PROJECT.bf.sounds if s.kind == "SEQ" and (0x03000000 | index) in s.detail["banks"]]
    return {"index": index, "label": b["label"], "file": b["file"], "instruments": bank.summary(),
            "waves": waves, "users": users[:50]}


def api_bank_field(q, body):
    PROJECT.require()
    with PROJECT.lock:
        index = int(body["index"])
        fid = PROJECT.bf.banks[index]["file"]
        bank = banks.Bank(PROJECT.ed.files[fid])
        bank.set_field(int(body["program"]), int(body["key"]), int(body["vel"]), body["name"], body["value"])
        PROJECT.ed.files[fid] = bytes(bank.blob)
        PROJECT.changed()
    return {"ok": True}


def api_wavearc(q, body):
    PROJECT.require()
    PROJECT.sync()
    index = int(q["index"])
    wa = PROJECT.bf.wavearcs[index]
    blob = PROJECT.bf.file_bytes(wa["file"])
    out = []
    for k, w in enumerate(fwav.fwar_waves(blob) if blob else []):
        i = F.fwav_info(w)
        out.append({"index": k, "rate": i["rate"], "channels": i["channels"], "samples": i["samples"],
                    "seconds": round(i["samples"] / i["rate"], 2), "loop": i["loop"],
                    "loopStart": i["loop_start"], "encoding": F.ENCODINGS.get(i.get("encoding", 2), "?"),
                    "bytes": len(w)})
    return {"index": index, "label": wa["label"] or f"WARC {index}", "file": wa["file"], "waves": out}


def api_wave_audio(q, body):
    PROJECT.require()
    w = PROJECT.waves.get(0x05000000 | int(q["warc"]), int(q["wave"]))
    pcm = w["pcm"]
    if pcm.shape[1] == 1:
        pcm = np.repeat(pcm, 2, axis=1)
    return ("audio/wav", render.to_wav(pcm[:, :2], w["rate"]))


def api_wave_export(q, body):
    PROJECT.require()
    warc, k = int(body["warc"]), int(body["wave"])
    path = dialogs.save_file("wav", "Export wave as", f"{PROJECT.label_of(0x05000000 | warc) or 'wave'}_{k}.wav")
    if not path:
        return {"cancelled": True}
    blob = PROJECT.bf.file_bytes(PROJECT.bf.wavearcs[warc]["file"])
    w = fwav.Wave.parse(fwav.fwar_waves(blob)[k])
    write_wav(path, w.pcm(), w.rate, w.loop_start if w.loop else None, w.samples if w.loop else None)
    return {"path": path}


def api_wave_replace(q, body):
    PROJECT.require()
    warc, k = int(body["warc"]), int(body["wave"])
    path = body.get("path") or dialogs.open_file("bfwav", "Replace wave with")
    if not path:
        return {"cancelled": True}

    def work(job):
        fid = PROJECT.bf.wavearcs[warc]["file"]
        waves = fwav.fwar_waves(PROJECT.ed.files[fid])
        if path.lower().endswith(".bfwav"):
            new = open(path, "rb").read()
            if new[:4] != b"FWAV" or new[4:6] != b"\xff\xfe":
                raise ApiError("not a little-endian (Switch) BFWAV")
        else:
            job.log.append("encoding DSP-ADPCM")
            pcm, rate, loop = read_wav(path)
            old = F.fwav_info(waves[k])
            keep = body.get("keepLoop") and old["loop"]
            # A sound that plays this wave `pitch` x faster than recorded plays the new one
            # at the file's own pitch if the wave says it was recorded at rate / pitch.
            pitch = float(body.get("pitch") or 1.0)
            if not 0.05 < pitch < 20:
                raise ApiError("pitch out of range")
            stored = max(1000, min(192000, round(rate / pitch)))
            if stored != rate:
                job.log.append(f"stored at {stored} Hz so it plays at {rate} Hz")
            new = pcm_to_fwav(pcm, stored, loop if loop is not None else (0 if keep else None),
                              loop is not None or bool(keep), log=job.log.append)[0]
        waves[k] = new
        with PROJECT.lock:
            PROJECT.ed.files[fid] = fwav.build_fwar(waves)
            PROJECT.changed()
        return {"ok": True}
    return start_job("Replacing wave", work)


# --- any sound: what it plays, export, replace --------------------------------
def api_sound_waves(q, body):
    """The waves a sound plays (from a render), how fast it plays them and which other
    sounds can play them too."""
    PROJECT.require()
    index = int(q["index"])

    def work(job):
        PROJECT.sync()
        s = PROJECT.bf.sounds[index]
        job.log.append(f"rendering {s.label}")
        _, res = PROJECT.render_sound(index)
        users = PROJECT.wave_users()
        out = []
        for (warc, k), tracks in sorted(res.waves.items()):
            w = PROJECT.waves.get(0x05000000 | warc, k)
            factors = [f for fs in tracks.values() for f in fs]
            lo, hi = min(factors), max(factors)
            one = hi - lo < 0.005 * hi
            others = [u for u in users.get((warc, k), []) if u != s.label]
            out.append({"warc": warc, "wave": k, "warcLabel": PROJECT.label_of(0x05000000 | warc),
                        "tracks": sorted(tracks), "notes": len(factors),
                        "seconds": round(w["samples"] / w["rate"], 3) if w else None,
                        "rate": w["rate"] if w else None, "loop": bool(w and w["loop"]),
                        "pitch": round((lo + hi) / 2, 4) if one else None,
                        "semitones": [round(12 * np.log2(lo), 2), round(12 * np.log2(hi), 2)],
                        "others": others[:40], "otherCount": len(others)})
        return {"index": index, "label": s.label, "kind": s.kind, "waves": out}
    return start_job("Finding the waves", work)


def api_sound_export(q, body):
    """Save what a sound plays (its tracks minus `mute`) as a WAV; a loop goes in a smpl
    chunk and the file ends at the loop end."""
    PROJECT.require()
    index = int(body["index"])
    s = PROJECT.bf.sounds[index]
    path = dialogs.save_file("wav", "Export sound as", f"{s.label}.wav")
    if not path:
        return {"cancelled": True}
    mute = {int(t) for t in body.get("mute") or ()}
    return start_job("Exporting", lambda job: export_sound(index, path, mute))


def export_sound(index, path, mute=()):
    PROJECT.sync()
    _, res = PROJECT.render_sound(index)
    pcm = res.mix(set(mute))
    loop = None
    if res.loop:
        loop = (int(round(res.loop[0] * res.rate)), int(round(res.loop[1] * res.rate)))
        pcm = pcm[:loop[1]]
    pcm = (np.clip(pcm, -1.0, 1.0) * 32767).astype(np.int16)
    write_wav(path, pcm, res.rate, *(loop or (None, None)))
    return {"path": path, "seconds": round(len(pcm) / res.rate, 3), "loop": loop is not None}


def api_group(q, body):
    PROJECT.require()
    PROJECT.sync()
    index = int(q["index"])
    g = PROJECT.bf.groups[index]
    blob = PROJECT.bf.file_bytes(g["file"])
    files, sets = edit.parse_fgrp(blob)
    users = PROJECT.file_users()
    return {"index": index, "label": g["label"], "file": g["file"],
            "files": [{"file": f, "label": users.get(f, "")} for f in files],
            "items": [{"id": i, "label": PROJECT.label_of(i), "flags": fl} for i, fl in sets]}


def api_group_flags(q, body):
    PROJECT.require()
    with PROJECT.lock:
        index = int(body["index"])
        fid = PROJECT.bf.groups[index]["file"]
        files, sets = edit.parse_fgrp(PROJECT.ed.files[fid])
        k = int(body["item"])
        sets[k] = (sets[k][0], int(body["flags"]) & 0xFFFFFFFF)
        PROJECT.ed.files[fid] = edit.build_fgrp(files, sets)
        PROJECT.changed()
    return {"ok": True}


def api_hex(q, body):
    PROJECT.require()
    blob = PROJECT.bf.file_bytes(int(q["file"])) or b""
    start = int(q.get("offset", 0))
    data = blob[start:start + 4096]
    return {"size": len(blob), "offset": start, "hex": data.hex()}


# --- custom music ------------------------------------------------------------
def api_pick(q, body):
    path = dialogs.open_file(body.get("kind", "wav"), body.get("title", "Choose a file"))
    if path:
        PROJECT.local_files.add(os.path.abspath(path))
    return {"path": path}


def api_analyze(q, body):
    path = os.path.abspath(body["path"])
    if not os.path.isfile(path):
        raise ApiError("file not found")
    PROJECT.local_files.add(path)
    pcm, rate, loop = read_wav(path)
    bpm, offset = estimate_beat(pcm, rate)
    x = pcm.astype(np.float32) / 32768.0
    return {"path": path, "name": os.path.basename(path), "rate": rate, "channels": pcm.shape[1],
            "samples": len(pcm), "seconds": len(pcm) / rate, "loopStart": loop, "bpm": bpm,
            "offset": round(offset, 3), "peaks": peaks(x, 2400)}


def api_bahs(q, body):
    path = os.path.abspath(body["path"])
    if path not in PROJECT.local_files:
        raise ApiError("not a file chosen in this session")
    with open(path, encoding="utf-8-sig") as f:
        return edit.parse_bahs(f.read())


def api_local_wav(q, body):
    path = os.path.abspath(q["path"])
    if path not in PROJECT.local_files:
        raise ApiError("not a file chosen in this session")
    with open(path, "rb") as f:
        return ("audio/wav", f.read())


def api_music_add(q, body):
    PROJECT.require()
    label = edit.custom_label(body["slot"], body.get("fast"))
    path = os.path.abspath(body["path"])

    def work(job):
        job.log.append("reading the song")
        pcm, rate, wav_loop = read_wav(path)
        loop = body.get("loop", True)
        ls = body.get("loopStart")
        ls = wav_loop if ls is None else int(ls)
        bpm, offset = estimate_beat(pcm, rate, body.get("bpm") or None)
        if body.get("offset") is not None:
            offset = float(body["offset"])
        job.log.append("encoding DSP-ADPCM (this takes a while)")
        blob, used, _ = pcm_to_fwav(pcm, rate, ls, loop, log=job.log.append)
        yoshi = None
        if body.get("yoshi"):
            job.log.append("encoding the Yoshi layer")
            ypcm, yrate, _ = read_wav(os.path.abspath(body["yoshi"]))
            if yrate != rate:
                raise ApiError(f"the Yoshi layer is {yrate} Hz, the song {rate} Hz: use the same rate")
            if ypcm.shape[1] != pcm.shape[1]:
                ypcm = np.repeat(ypcm[:, :1], pcm.shape[1], axis=1)
            ypcm = ypcm[:len(pcm)]
            if len(ypcm) < len(pcm):
                ypcm = np.concatenate([ypcm, np.zeros((len(pcm) - len(ypcm), pcm.shape[1]), np.int16)])
            yoshi = pcm_to_fwav(ypcm, rate, ls, loop, log=job.log.append)[0]
        pad = (len(used) - len(pcm)) / rate        # silence the encoder put in front for the loop
        bahs = body.get("bahs")
        bahs = [(float(t) + pad, int(k)) for t, k in bahs] if bahs else None
        job.log.append("building the archive")
        with PROJECT.lock:
            PROJECT.sync()
            data = edit.add_music(PROJECT.bf, label, blob, int(bpm), body.get("volume"), offset + pad, bahs, yoshi)
            dirty = True
            PROJECT.load(data, PROJECT.path)
            PROJECT.dirty = dirty
        return {"label": label, "bpm": int(bpm), "offset": round(offset, 3), "summary": PROJECT.summary()}
    return start_job(f"Adding {label}", work)


def api_music_remove(q, body):
    PROJECT.require()

    def work(job):
        with PROJECT.lock:
            PROJECT.sync()
            data = edit.remove_music(PROJECT.bf, body["label"])
            PROJECT.load(data, PROJECT.path)
            PROJECT.dirty = True
        return PROJECT.summary()
    return start_job(f"Removing {body['label']}", work)


# --- course music: beat track, loop and layers per state ---------------------------
ROLES = {1: "Song", 2: "Riding Yoshi", 3: "Third layer (muted by the game)"}
LOUDNESS_REFERENCE = "STRM_BGM_CHIJOU"   # 1-1's music


def _loudness(index):
    """How loud a course song plays (dB, RMS of its first minute in the normal state,
    with the sound's volume applied as volume / 127), or None if silent."""
    s = PROJECT.bf.sounds[index]
    _, res = PROJECT.render_sound(index)
    x = res.mix({2, 3})[: res.rate * 60]
    rms = float(np.sqrt(np.mean(x.astype(np.float64) ** 2))) if len(x) else 0.0
    if rms <= 0 or s.volume <= 0:
        return None
    return round(20 * np.log10(rms * s.volume / 127), 1)


def _reference_loudness():
    if PROJECT.reference is None:
        i = next((i for i, s in enumerate(PROJECT.bf.sounds) if s.label == LOUDNESS_REFERENCE), None)
        PROJECT.reference = _loudness(i) if i is not None else None
    return PROJECT.reference


def _course(index):
    PROJECT.sync()
    s = PROJECT.bf.sounds[index]
    if s.kind != "SEQ":
        raise ApiError("only sequence sounds have a beat track")
    return s


def api_course(q, body):
    PROJECT.require()
    index = int(q["index"])

    def work(job):
        s = _course(index)
        b = beat.read_beat(PROJECT.bf, s)
        layers = []
        for l in beat.layer_tracks(PROJECT.bf, s):
            w = PROJECT.waves.get(l["warc"], l["wave"])
            layers.append({**l, "role": ROLES.get(l["track"], f"Track {l['track']}"),
                           "warcIndex": l["warc"] & 0xFFFFFF, "warcLabel": PROJECT.label_of(l["warc"]),
                           "seconds": w and w["samples"] / w["rate"], "rate": w and w["rate"],
                           "loop": bool(w and w["loop"]), "loopStart": w and w["loop_start"] / w["rate"]})
        custom = index >= edit.VANILLA[edit.SOUND] and s.label.startswith("CUSTOM_BGM_")
        base = s.label[:-5] if s.label.endswith("_FAST") else s.label
        pair_label = base if s.label.endswith("_FAST") else base + "_FAST"
        pair = next(({"label": x.label, "index": i} for i, x in enumerate(PROJECT.bf.sounds)
                     if x.label == pair_label), None)
        return {"index": index, "label": s.label, "custom": custom, "fast": s.label.endswith("_FAST"),
                "tempo": b["tempo"], "timebase": b["timebase"], "spt": b["spt"],
                "events": b["events"], "loop": list(b["loop"]), "layers": layers, "pair": pair,
                "pairLabel": pair_label, "volume": s.volume, "loudness": _loudness(index),
                "reference": _reference_loudness(), "referenceLabel": LOUDNESS_REFERENCE}
    return start_job("Reading the beat track", work)


def api_course_beat(q, body):
    PROJECT.require()
    index = int(body["index"])

    def work(job):
        with PROJECT.lock:
            s = _course(index)
            old = beat.read_beat(PROJECT.bf, s)
            events = sorted((int(t), int(v), int(val)) for t, v, val in body["events"]
                            if int(v) in (beat.BAH, beat.ACCENT) and int(t) >= 0)
            for t, v, val in events:
                if v == beat.BAH and not 1 <= val <= 7 or v == beat.ACCENT and not 0 <= val <= 3:
                    raise ApiError(f"value {val} at tick {t} is out of range")
            ls = body.get("loopStart")
            ls = None if ls is None else int(ls)
            end = int(body["loopEnd"])
            if end <= 0 or (ls is not None and not 0 <= ls < end):
                raise ApiError("the loop must start before it ends")
            ed = PROJECT.ed
            start = s.detail["seq_opts"].get(0, 0)
            ed.files[s.file_id] = beat.write_beat(ed.files[s.file_id], start, old["tempo"], old["timebase"],
                                                  [e for e in events if e[0] < end], ls, end)
            moved = []
            if body.get("moveWaves", True) and (ls, end) != tuple(old["loop"]):
                spt = old["spt"]
                done = set()
                for l in beat.layer_tracks(PROJECT.bf, s):
                    key = (l["warc"], l["wave"])
                    if key in done:
                        continue
                    done.add(key)
                    fid = PROJECT.bf.wavearcs[l["warc"] & 0xFFFFFF]["file"]
                    waves = fwav.fwar_waves(ed.files[fid])
                    rate = F.fwav_info(waves[l["wave"]])["rate"]
                    waves[l["wave"]], used = beat.set_wave_loop(
                        waves[l["wave"]], 0 if ls is None else ls * spt * rate, end * spt * rate, ls is not None)
                    ed.files[fid] = fwav.build_fwar(waves)
                    moved.append({"track": l["track"], "loopStart": used / rate})
            if index >= edit.VANILLA[edit.SOUND]:
                bahs = any(v == beat.BAH for _, v, _ in events)
                param = s.options.get(31, 0)
                param = (param & ~edit.SONG_BAHS) | (edit.SONG_BAHS if bahs else 0)
                info.set_field(ed, "sound", index, "user0", param)
            PROJECT.changed()
        return {"ok": True, "events": len(events), "waves": moved}
    return start_job("Writing the beat track", work)


def api_course_layer(q, body):
    """Replace (or for added music add or remove) the layer a state plays."""
    PROJECT.require()
    index, track = int(body["index"]), int(body["track"])
    path = body.get("path")
    remove = body.get("remove")
    if not remove and not path:
        path = dialogs.open_file("wav", f"WAV for {ROLES.get(track, 'the layer')}")
        if not path:
            return {"cancelled": True}

    def work(job):
        with PROJECT.lock:
            s = _course(index)
            custom = index >= edit.VANILLA[edit.SOUND] and s.label.startswith("CUSTOM_BGM_")
            layers = {l["track"]: l for l in beat.layer_tracks(PROJECT.bf, s)}
            ref = layers.get(1)
            ref_info = None
            if ref:
                ref_wave = fwav.fwar_waves(PROJECT.bf.file_bytes(PROJECT.bf.wavearcs[ref["warc"] & 0xFFFFFF]["file"]))[ref["wave"]]
                ref_info = F.fwav_info(ref_wave)
            new = None
            if not remove:
                job.log.append("encoding DSP-ADPCM")
                pcm, rate, wav_loop = read_wav(os.path.abspath(path))
                if custom or track != 1:
                    # a layer plays in step with the song: same rate, length and loop
                    if ref_info and rate != ref_info["rate"]:
                        raise ApiError(f"the WAV is {rate} Hz, the song {ref_info['rate']} Hz: use the same rate")
                    if ref_info and track != 1:
                        pcm = match_length(pcm, np.zeros((ref_info["samples"], pcm.shape[1]), np.int16))
                if ref_info and track != 1:
                    ls, loop = ref_info["loop_start"], ref_info["loop"]
                elif track in layers and not custom:
                    old = F.fwav_info(fwav.fwar_waves(PROJECT.bf.file_bytes(
                        PROJECT.bf.wavearcs[layers[track]["warc"] & 0xFFFFFF]["file"]))[layers[track]["wave"]])
                    ls = wav_loop if wav_loop is not None else int(old["loop_start"] / old["rate"] * rate)
                    loop = old["loop"] and ls < len(pcm)
                else:
                    ls, loop = wav_loop or 0, True
                new = pcm_to_fwav(pcm, rate, ls, loop, log=job.log.append)[0]
            if custom:
                if track not in (1, 2):
                    raise ApiError("added music has a song (track 1) and a Yoshi layer (track 2)")
                data = edit.set_custom_layer(PROJECT.bf, s.label, "song" if track == 1 else "yoshi", new)
                PROJECT.load(data, PROJECT.path)
                PROJECT.dirty = True
            else:
                if remove:
                    raise ApiError("the game's songs keep their layers; replace one instead")
                if track not in layers:
                    raise ApiError("this song has no such layer")
                l = layers[track]
                fid = PROJECT.bf.wavearcs[l["warc"] & 0xFFFFFF]["file"]
                waves = fwav.fwar_waves(PROJECT.ed.files[fid])
                waves[l["wave"]] = new
                PROJECT.ed.files[fid] = fwav.build_fwar(waves)
                PROJECT.changed()
        return {"ok": True}
    return start_job("Removing the layer" if remove else "Setting the layer", work)


def api_pick_folder(q, body):
    path = dialogs.pick_folder(body.get("title", "Choose a folder"))
    return {"path": path}


def api_bulk_export(q, body):
    PROJECT.require()
    out_dir = (body.get("outDir") or "").strip().strip('"')
    if not out_dir:
        out_dir = dialogs.pick_folder("Export to folder")
    if not out_dir:
        return {"cancelled": True}
    out_dir = os.path.abspath(os.path.expandvars(out_dir))
    target = body.get("target", "sounds")
    fmt = body.get("fmt", "wav")
    mode = body.get("mode", "render")
    mute = [int(t) for t in (body.get("mute") or ())]

    def work(job):
        PROJECT.sync()
        if target == "wavearc":
            wi = int(body["warc"])
            return bulk.export_wavearc(PROJECT.bf, wi, out_dir, fmt=fmt, log=job.log.append)
        if target == "wavearcs":
            indices = [int(i) for i in body.get("indices", range(len(PROJECT.bf.wavearcs)))]
            return bulk.export_wavearcs(PROJECT.bf, indices, out_dir, fmt=fmt,
                                        subfolders=bool(body.get("subfolders", True)), log=job.log.append)
        indices = [int(i) for i in body.get("indices") or ()]
        if not indices:
            raise ApiError("no sounds selected to export")
        return bulk.export_sounds(PROJECT.bf, indices, out_dir, mode=mode, fmt=fmt,
                                  mute=mute, waves_cache=PROJECT.waves, log=job.log.append)
    return start_job("Bulk exporting", work)


def api_bulk_scan(q, body):
    PROJECT.require()
    folder = (body.get("folder") or "").strip().strip('"')
    if not folder:
        folder = dialogs.pick_folder("Choose folder to import from")
    if not folder:
        return {"cancelled": True}
    folder = os.path.abspath(os.path.expandvars(folder))
    kind = body.get("kind", "replace")
    warc = body.get("warc")
    warc = None if warc is None else int(warc)
    recursive = bool(body.get("recursive", True))
    start_slot = body.get("startSlot")
    start_slot = None if start_slot is None or start_slot == "" else int(start_slot)

    def work(job):
        PROJECT.sync()
        job.log.append(f"scanning {os.path.basename(folder) or folder}")
        if kind == "add":
            return bulk.scan_add_music(PROJECT.bf, folder, start_slot=start_slot)
        return bulk.scan_replace(PROJECT.bf, folder, warc_index=warc, recursive=recursive)
    return start_job("Scanning folder", work)


def api_bulk_replace(q, body):
    PROJECT.require()
    items = body.get("items") or []
    if not items:
        raise ApiError("no items selected to replace")
    keep_loop = bool(body.get("keepLoop", True))
    keep_pitch = bool(body.get("keepPitch", True))
    silence_others = bool(body.get("silenceOthers", False))

    def work(job):
        with PROJECT.lock:
            PROJECT.sync()
            res = bulk.apply_replace(PROJECT.bf, PROJECT.ed, items, keep_loop=keep_loop,
                                     keep_pitch=keep_pitch, silence_others=silence_others, log=job.log.append)
            if res["newData"] is not None:
                PROJECT.load(res["newData"], PROJECT.path)
                PROJECT.dirty = True
            elif res["replaced"] > 0:
                PROJECT.changed()
        return {"replaced": res["replaced"], "added": res["added"], "wavearcs": res["wavearcs"],
                "errors": res["errors"], "summary": PROJECT.summary()}
    return start_job("Bulk replacing", work)


def api_bulk_add(q, body):
    PROJECT.require()
    items = body.get("items") or []
    if not items:
        raise ApiError("no songs selected to add")
    volume = max(0, min(255, int(body.get("volume", 80))))
    loop = bool(body.get("loop", True))

    def work(job):
        with PROJECT.lock:
            PROJECT.sync()
            res = bulk.apply_add_music(PROJECT.bf, items, volume=volume, loop=loop, log=job.log.append)
            if res["data"] is not None:
                PROJECT.load(res["data"], PROJECT.path)
                PROJECT.dirty = True
        return {"added": res["added"], "errors": res["errors"], "summary": PROJECT.summary()}
    return start_job("Bulk adding music", work)


def api_job(q, body):
    job = JOBS.get(q["id"])
    if job is None:
        raise ApiError("unknown job")
    return job.json()


ROUTES = {
    ("GET", "/api/summary"): lambda q, b: PROJECT.summary(),
    ("GET", "/api/recent"): api_recent,
    ("GET", "/api/tree"): lambda q, b: (PROJECT.require(), PROJECT.sync(), PROJECT.tree())[2],
    ("GET", "/api/item"): api_item,
    ("GET", "/api/archive"): api_archive,
    ("GET", "/api/job"): api_job,
    ("GET", "/api/audio"): api_audio,
    ("GET", "/api/note"): api_note,
    ("GET", "/api/seq"): api_seq,
    ("GET", "/api/bank"): api_bank,
    ("GET", "/api/wavearc"): api_wavearc,
    ("GET", "/api/wave"): api_wave_audio,
    ("GET", "/api/group"): api_group,
    ("GET", "/api/hex"): api_hex,
    ("GET", "/api/local"): api_local_wav,
    ("POST", "/api/open"): api_open,
    ("POST", "/api/save"): api_save,
    ("POST", "/api/field"): api_field,
    ("POST", "/api/render"): lambda q, b: api_render(b, b),
    ("POST", "/api/seq"): api_seq_compile,
    ("POST", "/api/bank"): api_bank_field,
    ("POST", "/api/wave/export"): api_wave_export,
    ("POST", "/api/wave/replace"): api_wave_replace,
    ("POST", "/api/group"): api_group_flags,
    ("POST", "/api/pick"): api_pick,
    ("POST", "/api/pick/folder"): api_pick_folder,
    ("POST", "/api/bulk/export"): api_bulk_export,
    ("POST", "/api/bulk/scan"): api_bulk_scan,
    ("POST", "/api/bulk/replace"): api_bulk_replace,
    ("POST", "/api/bulk/add"): api_bulk_add,
    ("POST", "/api/analyze"): api_analyze,
    ("POST", "/api/bahs"): api_bahs,
    ("POST", "/api/music/add"): api_music_add,
    ("POST", "/api/music/remove"): api_music_remove,
    ("GET", "/api/sound/waves"): api_sound_waves,
    ("POST", "/api/sound/export"): api_sound_export,
    ("GET", "/api/course"): api_course,
    ("POST", "/api/course/beat"): api_course_beat,
    ("POST", "/api/course/layer"): api_course_layer,
}


class Handler(BaseHTTPRequestHandler):
    token = None
    last_seen = time.time()
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, ctype, data, cache=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=3600" if cache else "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def handle_one(self, method):
        if not self._host_ok():
            return self._send(403, "text/plain", b"forbidden")
        u = urlparse(self.path)
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        if not u.path.startswith("/api/"):
            path = "index.html" if u.path in ("/", "") else u.path.lstrip("/")
            full = os.path.normpath(os.path.join(STATIC, path))
            if not full.startswith(STATIC) or not os.path.isfile(full):
                return self._send(404, "text/plain", b"not found")
            with open(full, "rb") as f:
                data = f.read()
            return self._send(200, mimetypes.guess_type(full)[0] or "application/octet-stream", data)
        if (self.headers.get("X-Token") or q.get("t")) != Handler.token:
            return self._send(403, "application/json", b'{"error":"bad token"}')
        Handler.last_seen = time.time()
        fn = ROUTES.get((method, u.path))
        if fn is None:
            return self._send(404, "application/json", b'{"error":"no such call"}')
        body = {}
        if method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                body = json.loads(self.rfile.read(n))
        key = (method, u.path, json.dumps({k: v for k, v in q.items() if k != "t"}, sort_keys=True),
               json.dumps(body, sort_keys=True))
        try:
            out = _single_flight(key, lambda: fn(q, body))
        except (ApiError, ValueError, KeyError, IndexError) as e:
            msg = str(e).strip("'\"") or type(e).__name__
            return self._send(400, "application/json", json.dumps({"error": msg}).encode())
        except Exception as e:
            traceback.print_exc()
            return self._send(500, "application/json", json.dumps({"error": f"{type(e).__name__}: {e}"}).encode())
        if isinstance(out, tuple):
            return self._send(200, out[0], out[1])
        return self._send(200, "application/json", json.dumps(out, default=_json_default).encode())

    def do_GET(self):
        self.handle_one("GET")

    def do_POST(self):
        self.handle_one("POST")


INFLIGHT = {}
INFLIGHT_LOCK = threading.Lock()


def _single_flight(key, call):
    """Run `call` once for identical requests that arrive while it runs (a double click on
    Render, Apply or Save): the later ones wait and get the same answer."""
    with INFLIGHT_LOCK:
        entry = INFLIGHT.get(key)
        owner = entry is None
        if owner:
            entry = INFLIGHT[key] = {"done": threading.Event()}
    if owner:
        REQUEST.key = key
        try:
            entry["out"] = (True, call())
        except Exception as e:
            entry["out"] = (False, e)
        finally:
            REQUEST.key = None
            with INFLIGHT_LOCK:
                INFLIGHT.pop(key, None)
            entry["done"].set()
    else:
        entry["done"].wait()
    ok, out = entry["out"]
    if not ok:
        raise out
    return out


def _json_default(o):
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return float(o)
    if isinstance(o, (bytes, bytearray)):
        return o.hex()
    if isinstance(o, tuple):
        return list(o)
    raise TypeError(type(o).__name__)


def make_server(port=0):
    Handler.token = secrets.token_urlsafe(18)
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    return srv
