"""Bulk export, bulk replace, and bulk add custom music for Sound.bfsar.

Used by both the Studio web app and the CLI.
"""
import os
import re

import numpy as np

from . import beat, edit, fwav, render
from . import formats as F
from .audio import estimate_beat, match_length, pcm_to_fwav, read_wav, silent_wave, write_wav

AUDIO_EXTS = {".wav", ".bfwav"}
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(name):
    return _BAD_CHARS.sub("_", name).strip() or "unnamed"


def warc_label(bf, index):
    wa = bf.wavearcs[index]
    return wa["label"] or f"WARC_{index}"


def wave_users(bf):
    """{(wavearc index, wave index): [sound labels]} for every sound in `bf`."""
    out = {}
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
    return out


def sound_layers(bf, s):
    """[(layer_name, warc_index, wave_index)] for a WSD or course SEQ sound."""
    blob = bf.file_bytes(s.file_id)
    if s.kind == "WSD":
        return [(f"wave{k}", a & 0xFFFFFF, i)
                for k, (a, i) in enumerate(F.fwsd_sound_waves(blob, s.detail["index"]))]
    if s.kind == "SEQ":
        try:
            tracks = beat.layer_tracks(bf, s)
            if tracks:
                return [(f"track{l['track']}_prg{l['program']}", l["warc"] & 0xFFFFFF, l["wave"])
                        for l in tracks]
        except ValueError:
            pass
    return []


# --- bulk export -------------------------------------------------------------
def export_wavearc(bf, warc_index, out_dir, fmt="wav", prefix=None, log=None):
    """Export every wave in `bf.wavearcs[warc_index]` as WAV, BFWAV, or both."""
    os.makedirs(out_dir, exist_ok=True)
    wa = bf.wavearcs[warc_index]
    blob = bf.file_bytes(wa["file"])
    waves = fwav.fwar_waves(blob) if blob else []
    width = max(3, len(str(max(0, len(waves) - 1))))
    if prefix is None:
        prefix = f"{safe_name(warc_label(bf, warc_index))}_"
    exported, errors = 0, []
    for k, raw in enumerate(waves):
        base = os.path.join(out_dir, f"{prefix}{k:0{width}d}")
        if log and (k == 0 or (k + 1) % 10 == 0 or k + 1 == len(waves)):
            log(f"{warc_label(bf, warc_index)}: {k + 1}/{len(waves)}")
        try:
            if fmt in ("bfwav", "both"):
                with open(base + ".bfwav", "wb") as f:
                    f.write(raw)
            if fmt in ("wav", "both"):
                w = fwav.Wave.parse(raw)
                write_wav(base + ".wav", w.pcm(), w.rate,
                          w.loop_start if w.loop else None, w.samples if w.loop else None)
            exported += 1
        except Exception as e:
            errors.append(f"{warc_label(bf, warc_index)} #{k}: {e}")
    return {"exported": exported, "total": len(waves), "errors": errors, "outDir": out_dir}


def export_wavearcs(bf, warc_indices, out_dir, fmt="wav", subfolders=True, log=None):
    """Export multiple wave archives to `out_dir`."""
    os.makedirs(out_dir, exist_ok=True)
    exported, total, errors = 0, 0, []
    for n, wi in enumerate(warc_indices):
        label = safe_name(warc_label(bf, wi))
        sub = os.path.join(out_dir, label) if subfolders else out_dir
        if log:
            log(f"[{n + 1}/{len(warc_indices)}] {label}")
        r = export_wavearc(bf, wi, sub, fmt=fmt, prefix=f"{label}_", log=None)
        exported += r["exported"]
        total += r["total"]
        errors.extend(r["errors"])
    return {"exported": exported, "total": total, "errors": errors, "outDir": out_dir}


def export_sounds(bf, sound_indices, out_dir, mode="render", fmt="wav", mute=(), waves_cache=None, log=None):
    """Export multiple sounds to `out_dir`.

    mode="render": renders each sound as the game plays it -> `<label>.wav` (with loop).
    mode="layers": exports the raw wave(s)/layer(s) each sound plays as WAV/BFWAV/both.
    """
    os.makedirs(out_dir, exist_ok=True)
    if waves_cache is None:
        waves_cache = render.Waves(bf)
    fwar_cache = {}

    def get_fwar(warc_idx):
        if warc_idx not in fwar_cache:
            blob = bf.file_bytes(bf.wavearcs[warc_idx]["file"])
            fwar_cache[warc_idx] = fwav.fwar_waves(blob) if blob else []
        return fwar_cache[warc_idx]

    exported, skipped, errors = 0, [], []
    mute_set = set(mute)
    for n, idx in enumerate(sound_indices):
        s = bf.sounds[idx]
        if log:
            log(f"[{n + 1}/{len(sound_indices)}] {s.label}")
        if s.kind not in ("SEQ", "WSD"):
            skipped.append(s.label)
            continue
        try:
            if mode == "render":
                res = render.render(bf, s, waves_cache)
                pcm = res.mix(mute_set)
                if len(pcm) == 0:
                    skipped.append(s.label)
                    continue
                loop = None
                if res.loop:
                    loop = (int(round(res.loop[0] * res.rate)), int(round(res.loop[1] * res.rate)))
                    pcm = pcm[:loop[1]]
                pcm16 = (np.clip(pcm, -1.0, 1.0) * 32767).astype(np.int16)
                out_path = os.path.join(out_dir, f"{safe_name(s.label)}.wav")
                write_wav(out_path, pcm16, res.rate, *(loop or (None, None)))
                exported += 1
            else:
                layers = sound_layers(bf, s)
                if not layers:
                    # Non-course SEQ: discover the waves it plays via lightweight sequencer run
                    res = _seq_waves(bf, s)
                    if not res:
                        skipped.append(s.label)
                        continue
                    layers = [(f"wave{k}" if len(res) > 1 else "", warc, wi)
                              for k, (warc, wi) in enumerate(sorted(res))]
                for lname, warc_idx, wi in layers:
                    raw = get_fwar(warc_idx)[wi]
                    stem = f"{safe_name(s.label)}.{lname}" if lname else safe_name(s.label)
                    base = os.path.join(out_dir, stem)
                    if fmt in ("bfwav", "both"):
                        with open(base + ".bfwav", "wb") as f:
                            f.write(raw)
                    if fmt in ("wav", "both"):
                        w = fwav.Wave.parse(raw)
                        write_wav(base + ".wav", w.pcm(), w.rate,
                                  w.loop_start if w.loop else None, w.samples if w.loop else None)
                    exported += 1
        except Exception as e:
            errors.append(f"{s.label}: {e}")
    return {"exported": exported, "skipped": skipped, "errors": errors, "outDir": out_dir}


def _seq_waves(bf, s):
    """{(warc_index, wave_index): [pitch_factors]} played by a SEQ sound, without synthesizing audio."""
    if s.kind != "SEQ":
        return {}
    blob = bf.file_bytes(s.file_id)
    if not blob or blob[:4] != b"FSEQ":
        return {}
    data = F.fseq_data(blob)
    start = s.detail["seq_opts"].get(0, 0)
    r = render.Sequencer(bf).run(data, start, s.detail["banks"], max_seconds=60,
                                 track_flags=s.detail.get("track_flags") or None, synth=False)
    out = {}
    for (warc, k), tracks in r.waves.items():
        out[(warc, k)] = [f for fs in tracks.values() for f in fs]
    return out


# --- bulk replace: scan & apply ----------------------------------------------
def _collect_audio_files(folder, recursive=True):
    folder = os.path.abspath(folder)
    if not os.path.isdir(folder):
        raise ValueError(f"folder does not exist: {folder}")
    found = []
    if recursive:
        for root, dirs, files in os.walk(folder):
            dirs.sort()
            for fn in sorted(files):
                ext = os.path.splitext(fn)[1].lower()
                if ext in AUDIO_EXTS:
                    full = os.path.join(root, fn)
                    found.append((os.path.relpath(full, folder), full, ext))
    else:
        for fn in sorted(os.listdir(folder)):
            full = os.path.join(folder, fn)
            ext = os.path.splitext(fn)[1].lower()
            if os.path.isfile(full) and ext in AUDIO_EXTS:
                found.append((fn, full, ext))
    return found


def _parse_wave_index_for_warc(stem, label):
    """Extract wave index from a filename stem when targeting a specific wave archive."""
    s = stem.strip()
    if s.isdigit():
        return int(s)
    lo = s.lower()
    ll = label.lower()
    if lo.startswith(ll) and len(s) > len(label) and s[len(label)] in "_.-# ":
        rest = s[len(label) + 1:].strip()
        if rest.isdigit():
            return int(rest)
    m = re.search(r"(?:^|[_.\s#-]|wave)(\d+)$", lo)
    if m:
        return int(m.group(1))
    return None


def _pitch_info(factors):
    if not factors:
        return None, None
    lo, hi = min(factors), max(factors)
    if hi - lo < 0.005 * hi:
        p = round((lo + hi) / 2, 4)
        st = round(float(12 * np.log2(p)), 2)
        return p, st
    return None, None


def scan_replace(bf, folder, warc_index=None, recursive=True):
    """Scan `folder` for .wav/.bfwav files and match them to waves/sounds in `bf`.

    When `warc_index` is given, matches files to wave indices in that wave archive.
    Otherwise matches across the whole archive by:
      1. `<WARC_LABEL>/<index>.<ext>` or `<WARC_LABEL>_<index>.<ext>` / `<WARC_LABEL>.<index>.<ext>`
      2. `<SOUND_LABEL>.<layer>.<ext>` (e.g. `STRM_BGM_CHIJOU.track1_prg0.wav`, `.track1.wav`, `.wave0.wav`)
      3. `<SOUND_LABEL>.<ext>` (WSD sounds, course music track 1, or single-wave SEQ sounds)
      4. `CUSTOM_BGM_<nn>[_FAST].wav` not yet in the archive -> queued as `add_custom`
    """
    files = _collect_audio_files(folder, recursive=recursive)
    users = wave_users(bf)
    warc_counts = {}

    def get_warc_count(wi):
        if wi not in warc_counts:
            wa = bf.wavearcs[wi]
            if wa.get("wave_count") is not None:
                warc_counts[wi] = wa["wave_count"]
            else:
                blob = bf.file_bytes(wa["file"])
                warc_counts[wi] = len(fwav.fwar_waves(blob)) if blob else 0
        return warc_counts[wi]

    matched, unmatched = [], []

    if warc_index is not None:
        wlabel = warc_label(bf, warc_index)
        count = get_warc_count(warc_index)
        seen = {}
        for rel, full, ext in files:
            stem = os.path.splitext(os.path.basename(rel))[0]
            k = _parse_wave_index_for_warc(stem, wlabel)
            if k is None:
                unmatched.append({"file": rel, "reason": "no wave number in filename"})
                continue
            if not 0 <= k < count:
                unmatched.append({"file": rel, "reason": f"wave #{k} out of range (0–{count - 1})"})
                continue
            warn = None
            if k in seen:
                warn = f"duplicate target (also {seen[k]})"
            seen[k] = rel
            u = users.get((warc_index, k), [])
            matched.append({
                "id": len(matched), "file": rel, "path": full, "ext": ext,
                "action": "replace_wave", "target": f"{wlabel} #{k}",
                "soundIndex": None, "soundLabel": None,
                "warc": warc_index, "warcLabel": wlabel, "wave": k,
                "pitch": None, "semitones": None, "isCourse": False, "otherLayers": [],
                "otherCount": len(u), "others": u[:10], "warning": warn,
            })
        return {"folder": os.path.abspath(folder), "warc": warc_index, "matched": matched, "unmatched": unmatched}

    # Whole-archive lookup tables
    sounds_by_label = {s.label.lower(): (i, s) for i, s in enumerate(bf.sounds)}
    warcs_by_label = {}
    for i in range(len(bf.wavearcs)):
        lbl = warc_label(bf, i).lower()
        warcs_by_label[lbl] = i
        warcs_by_label[f"warc_{i}"] = i
        warcs_by_label[f"warc {i}"] = i

    seen_targets = {}

    def add_match(rel, full, ext, warc, k, target, sound_idx=None, sound_label=None,
                  pitch=None, semitones=None, is_course=False, other_layers=()):
        key = (warc, k)
        warn = None
        if key in seen_targets:
            warn = f"duplicate target (also {seen_targets[key]})"
        seen_targets[key] = rel
        u = [lbl for lbl in users.get(key, []) if lbl != sound_label]
        matched.append({
            "id": len(matched), "file": rel, "path": full, "ext": ext,
            "action": "replace_wave", "target": target,
            "soundIndex": sound_idx, "soundLabel": sound_label,
            "warc": warc, "warcLabel": warc_label(bf, warc), "wave": k,
            "pitch": pitch, "semitones": semitones,
            "isCourse": is_course, "otherLayers": list(other_layers),
            "otherCount": len(u), "others": u[:10], "warning": warn,
        })

    for rel, full, ext in files:
        parent = os.path.basename(os.path.dirname(rel)).lower() if os.path.dirname(rel) else ""
        stem = os.path.splitext(os.path.basename(rel))[0]
        stem_lo = stem.lower()

        # 1. Parent folder is a wave archive label
        if parent and parent in warcs_by_label:
            wi = warcs_by_label[parent]
            wlabel = warc_label(bf, wi)
            k = _parse_wave_index_for_warc(stem, wlabel)
            if k is not None and 0 <= k < get_warc_count(wi):
                add_match(rel, full, ext, wi, k, f"{wlabel} #{k}")
                continue

        # 2. Exact sound label match
        if stem_lo in sounds_by_label:
            idx, s = sounds_by_label[stem_lo]
            if s.kind == "WSD":
                ws = F.fwsd_sound_waves(bf.file_bytes(s.file_id), s.detail["index"])
                if not ws:
                    unmatched.append({"file": rel, "reason": f"{s.label} has no waves"})
                    continue
                warc, k = ws[0][0] & 0xFFFFFF, ws[0][1]
                add_match(rel, full, ext, warc, k, f"{s.label} ({warc_label(bf, warc)} #{k})",
                          sound_idx=idx, sound_label=s.label)
                continue
            elif s.kind == "SEQ":
                layers = sound_layers(bf, s)
                if layers:
                    # Course music: replace track 1, remember other layers for optional silence_others
                    lname, warc, k = layers[0]
                    others = [(w, wi) for _, w, wi in layers[1:]]
                    add_match(rel, full, ext, warc, k, f"{s.label} ({lname})",
                              sound_idx=idx, sound_label=s.label, is_course=len(others) > 0, other_layers=others)
                    continue
                sw = _seq_waves(bf, s)
                if len(sw) == 1:
                    (warc, k), factors = next(iter(sw.items()))
                    p, st = _pitch_info(factors)
                    add_match(rel, full, ext, warc, k, f"{s.label} ({warc_label(bf, warc)} #{k})",
                              sound_idx=idx, sound_label=s.label, pitch=p, semitones=st)
                    continue
                elif len(sw) > 1:
                    unmatched.append({"file": rel, "reason": f"{s.label} plays {len(sw)} waves (target a wave archive or layer)"})
                    continue
                else:
                    unmatched.append({"file": rel, "reason": f"{s.label} plays no waves"})
                    continue
            else:
                unmatched.append({"file": rel, "reason": f"{s.label} is unsupported kind {s.kind}"})
                continue

        # 3. <SOUND_LABEL>.<layer>
        if "." in stem:
            slabel, layer = stem.split(".", 1)
            if slabel.lower() in sounds_by_label:
                idx, s = sounds_by_label[slabel.lower()]
                layers = sound_layers(bf, s)
                pick = next((l for l in layers if l[0].lower() == layer.lower()
                             or l[0].lower().startswith(layer.lower() + "_")), None)
                if pick:
                    lname, warc, k = pick
                    add_match(rel, full, ext, warc, k, f"{s.label}.{lname}",
                              sound_idx=idx, sound_label=s.label)
                    continue
                unmatched.append({"file": rel, "reason": f"unknown layer '{layer}' for {s.label}"})
                continue

        # 4. <WARC_LABEL>_<k> or <WARC_LABEL>.<k>
        m = re.match(r"^(.+?)[_.](\d+)$", stem)
        if m and m.group(1).lower() in warcs_by_label:
            wi = warcs_by_label[m.group(1).lower()]
            k = int(m.group(2))
            count = get_warc_count(wi)
            if 0 <= k < count:
                add_match(rel, full, ext, wi, k, f"{warc_label(bf, wi)} #{k}")
                continue
            unmatched.append({"file": rel, "reason": f"{warc_label(bf, wi)} #{k} out of range (0–{count - 1})"})
            continue

        # 5. New CUSTOM_BGM_<nn>[_FAST].wav
        m = re.match(r"^CUSTOM_BGM_(\d{1,2})(_FAST)?$", stem, re.IGNORECASE)
        if m and ext == ".wav":
            slot = int(m.group(1))
            fast = bool(m.group(2))
            lbl = edit.custom_label(slot, fast)
            matched.append({
                "id": len(matched), "file": rel, "path": full, "ext": ext,
                "action": "add_custom", "target": f"{lbl} (new custom music)",
                "slot": slot, "fast": fast, "soundIndex": None, "soundLabel": lbl,
                "warc": None, "warcLabel": None, "wave": None,
                "pitch": None, "semitones": None, "isCourse": True, "otherLayers": [],
                "otherCount": 0, "others": [], "warning": None,
            })
            continue

        unmatched.append({"file": rel, "reason": "no matching sound or wave archive"})

    return {"folder": os.path.abspath(folder), "warc": None, "matched": matched, "unmatched": unmatched}


def _encode_replacement(path, old_fwav, keep_loop=True, pitch=None, log=None):
    """Turn a .wav or .bfwav into Switch FWAV bytes for replacing `old_fwav`."""
    if path.lower().endswith(".bfwav"):
        with open(path, "rb") as f:
            new = f.read()
        if new[:4] != b"FWAV" or new[4:6] != b"\xff\xfe":
            raise ValueError(f"{os.path.basename(path)}: not a little-endian (Switch) BFWAV")
        return new, F.fwav_info(new)
    pcm, rate, wav_loop = read_wav(path)
    old = F.fwav_info(old_fwav)
    keep = bool(keep_loop) and old["loop"]
    stored = rate
    if pitch is not None and 0.05 < float(pitch) < 20:
        stored = max(1000, min(192000, round(rate / float(pitch))))
    new = pcm_to_fwav(pcm, stored, wav_loop if wav_loop is not None else (0 if keep else None),
                      wav_loop is not None or keep, log=log or (lambda *_: None))[0]
    return new, F.fwav_info(new)


def apply_replace(bf, ed, items, keep_loop=True, keep_pitch=True, silence_others=False, log=None):
    """Apply matched items from `scan_replace` to `ed` (an `edit.Editor` for `bf`).

    Returns `{"replaced": int, "added": int, "wavearcs": int, "errors": [...], "newData": bytes | None}`.
    `newData` is non-None only when `add_custom` items were also applied (which rebuild the archive).
    """
    wave_items = [it for it in items if it.get("action") == "replace_wave"]
    add_items = [it for it in items if it.get("action") == "add_custom"]

    fwar_waves_map = {}
    replaced, errors = 0, []

    def get_waves(warc_idx):
        fid = bf.wavearcs[warc_idx]["file"]
        if fid not in fwar_waves_map:
            fwar_waves_map[fid] = list(fwav.fwar_waves(ed.files[fid]))
        return fid, fwar_waves_map[fid]

    for n, it in enumerate(wave_items):
        if log:
            log(f"[{n + 1}/{len(wave_items)}] {os.path.basename(it['path'])} -> {it.get('target', '')}")
        try:
            warc, k = int(it["warc"]), int(it["wave"])
            fid, waves = get_waves(warc)
            pitch = it.get("pitch") if (keep_pitch and it.get("pitch") and abs(it.get("semitones") or 0) >= 0.05) else None
            new_blob, new_info = _encode_replacement(it["path"], waves[k], keep_loop=keep_loop, pitch=pitch)
            waves[k] = new_blob
            replaced += 1
            if silence_others and it.get("otherLayers"):
                quiet = silent_wave(new_info["rate"], new_info["channels"])
                for owarc, ok in it["otherLayers"]:
                    _, owaves = get_waves(int(owarc))
                    owaves[int(ok)] = quiet
        except Exception as e:
            errors.append(f"{it.get('file', it.get('path'))}: {e}")

    for fid, waves in fwar_waves_map.items():
        ed.files[fid] = fwav.build_fwar(waves)

    new_data = None
    added = 0
    if add_items:
        cur_bf = bf if not fwar_waves_map else type(bf)(ed.build())
        res = apply_add_music(cur_bf, add_items, log=log)
        new_data = res["data"]
        added = res["added"]
        errors.extend(res["errors"])

    return {"replaced": replaced, "added": added, "wavearcs": len(fwar_waves_map),
            "errors": errors, "newData": new_data}


# --- bulk add custom music ---------------------------------------------------
def scan_add_music(bf, folder, start_slot=None):
    """Scan `folder` for .wav files to add as CUSTOM_BGM_nn slots.

    Pairs `name_yoshi.wav` with `name.wav` and `name_fast.wav` with `name.wav` (same slot, `_FAST`).
    """
    folder = os.path.abspath(folder)
    if not os.path.isdir(folder):
        raise ValueError(f"folder does not exist: {folder}")
    wavs = sorted(fn for fn in os.listdir(folder)
                  if os.path.isfile(os.path.join(folder, fn)) and fn.lower().endswith(".wav"))
    existing = {s.label for s in bf.sounds}
    used_slots = set()
    for lbl in existing:
        m = re.match(r"^CUSTOM_BGM_(\d{2})$", lbl)
        if m:
            used_slots.add(int(m.group(1)))

    # Separate yoshi layers first
    yoshi_map = {}
    songs = []
    for fn in wavs:
        stem = os.path.splitext(fn)[0]
        if stem.lower().endswith("_yoshi"):
            yoshi_map[stem[:-6].lower()] = fn
        else:
            songs.append(fn)

    # First pass: group normal and _fast files by base name
    next_slot = 0 if start_slot is None else max(0, min(99, int(start_slot)))

    def alloc_slot():
        nonlocal next_slot
        while next_slot < 100 and (next_slot in used_slots):
            next_slot += 1
        s = min(next_slot, 99)
        used_slots.add(s)
        next_slot = s + 1
        return s

    base_slots = {}
    planned = []
    for fn in songs:
        stem = os.path.splitext(fn)[0]
        m = re.match(r"^CUSTOM_BGM_(\d{1,2})(_FAST)?$", stem, re.IGNORECASE)
        if m:
            slot = int(m.group(1))
            fast = bool(m.group(2))
            used_slots.add(slot)
        else:
            fast = stem.lower().endswith("_fast")
            base = stem[:-5].lower() if fast else stem.lower()
            if base not in base_slots:
                base_slots[base] = alloc_slot()
            slot = base_slots[base]
        lbl = edit.custom_label(slot, fast)
        yfile = yoshi_map.get(stem.lower())
        planned.append({
            "file": fn, "path": os.path.join(folder, fn),
            "slot": slot, "fast": fast, "label": lbl,
            "yoshiFile": yfile, "yoshi": os.path.join(folder, yfile) if yfile else None,
            "exists": lbl in existing,
        })
    return {"folder": folder, "items": planned}


def apply_add_music(bf, items, volume=80, loop=True, log=None):
    """Encode and add multiple WAVs as custom music in a single archive rebuild."""
    music = list(edit.custom_music(bf))
    vanilla_labels = set(bf.strings) - {m[0] for m in music}
    added, errors = 0, []

    for n, it in enumerate(items):
        lbl = edit.custom_label(it["slot"], it.get("fast"))
        if log:
            log(f"[{n + 1}/{len(items)}] {lbl} <- {os.path.basename(it['path'])}")
        try:
            if lbl in vanilla_labels:
                raise ValueError(f"{lbl} is a game sound; cannot add")
            pcm, rate, wav_loop = read_wav(os.path.abspath(it["path"]))
            use_loop = bool(it.get("loop", loop))
            ls = it.get("loopStart")
            ls = wav_loop if ls is None else int(ls)
            bpm, offset = estimate_beat(pcm, rate, it.get("bpm") or None)
            if it.get("offset") is not None:
                offset = float(it["offset"])
            blob, used, _ = pcm_to_fwav(pcm, rate, ls, use_loop, log=lambda *_: None)
            yoshi_blob = None
            if it.get("yoshi"):
                ypcm, yrate, _ = read_wav(os.path.abspath(it["yoshi"]))
                if yrate != rate:
                    raise ValueError(f"Yoshi layer is {yrate} Hz, song is {rate} Hz")
                yoshi_blob = pcm_to_fwav(match_length(ypcm, pcm), rate, ls, use_loop, log=lambda *_: None)[0]
            pad = (len(used) - len(pcm)) / rate
            info = F.fwav_info(blob)
            seq_blob, _ = edit.build_beat_seq(
                lbl, int(bpm), info["samples"] / info["rate"],
                info["loop_start"] / info["rate"] if info["loop"] else None,
                offset + pad, None, yoshi_blob is not None,
            )
            vol = it.get("volume", volume)
            music = [m for m in music if m[0] != lbl]
            music.append((lbl, blob, int(bpm), vol, offset + pad, seq_blob, yoshi_blob, 0))
            added += 1
        except Exception as e:
            errors.append(f"{lbl} ({os.path.basename(it['path'])}): {e}")

    data = edit.set_custom_music(bf, music) if added else None
    return {"added": added, "errors": errors, "data": data}
