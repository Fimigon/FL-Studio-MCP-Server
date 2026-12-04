"""Route D: edit an existing FL Studio 2025/2026 project file in place, without PyFLP.

Fills the gaps FL's live scripting API leaves:
  * add an instrument channel (FLEX, FL Keys, Sytrus, 3x Osc, ...) by cloning a
    channel block from one of FL's own shipped projects, which are FL 25+ saves;
  * add an Audio Clip channel for a .wav (e.g. VOCALOID vocals);
  * place pattern clips and audio clips on the playlist at any bar and track.

Edits go through fl_studio_mcp.flp_raw, which round-trips FL 25/26 files byte
for byte. FL must not have the project open while it is edited here: close it
(or the project) first and reopen it afterwards. A .bak copy is written first.
"""
from __future__ import annotations

import glob
import os
import shutil
import struct
import wave
from contextlib import closing
from pathlib import Path
from typing import Any

from fl_studio_mcp.flp_raw import (
    EV_CHANNEL_NAME, EV_CHANNEL_NEW, EV_CHANNEL_TYPE, EV_PATTERN_NEW, EV_PLAYLIST, EV_PLUGIN_NAME,
    EV_SAMPLE_PATH, PATTERN_BASE, Event, Flp, text,
)

EV_CHANNEL_END = 51        # last event of every channel block in FL 25/26 saves
EV_PATTERN_NAME = 193
EV_PATTERN_NOTES = 224
EV_VERSION = 199
ITEM_SIZE = 80             # playlist item record size in FL 25/26 (32-byte core + 48-byte trailer)
NOTE_SIZE = 24
TRACKS = 500
FL_DATA = os.environ.get("FL_STUDIO_DATA", r"C:\Program Files\Image-Line\FL Studio 2026\Data")
AUDIO = "audio clip"


def status() -> str:
    return "Route D (in-place .flp edits: instruments, audio clips, playlist placement): live"


# ---- channel blocks -------------------------------------------------------

def _blocks(f: Flp) -> list[tuple[int, int]]:
    """(start, end_exclusive) per channel: from ChannelID.New through the block's closing event 51."""
    out = []
    for s in f.find(EV_CHANNEL_NEW):
        e = next((j for j in range(s + 1, len(f.events)) if f.events[j].id == EV_CHANNEL_END), None)
        if e is None:
            raise ValueError("channel block without its closing event; is this an FL 25+ save?")
        out.append((s, e + 1))
    return out


def _block_info(f: Flp, s: int, e: int) -> dict:
    ev = f.events[s:e]
    get = lambda i: next((x for x in ev if x.id == i), None)
    name, plug, typ, smp = get(EV_CHANNEL_NAME), get(EV_PLUGIN_NAME), get(EV_CHANNEL_TYPE), get(EV_SAMPLE_PATH)
    dec = lambda x: x.data.decode("utf-16-le", "ignore").rstrip("\0") if x else None
    kind = {0: "sampler", 2: "instrument", 3: "layer", 4: "audio clip", 5: "automation clip"}
    return {"iid": f.events[s].value, "type": kind.get(typ.value if typ else -1, typ.value if typ else None),
            "name": dec(name) or dec(plug) or "", "plugin": dec(plug), "sample": dec(smp)}


def _version(f: Flp) -> str:
    e = next((x for x in f.events if x.id == EV_VERSION), None)
    return e.data.decode("ascii", "ignore").rstrip("\0") if e else "?"


def _check_modern(f: Flp, what: str) -> None:
    major = _version(f).split(".")[0]
    if not major.isdigit() or int(major) < 25:
        raise ValueError(f"{what} was saved by FL {_version(f)}; these edits need an FL 2025/2026 save. "
                         "Open it in FL Studio 2026 and save it once.")


# ---- donors ----------------------------------------------------------------

def _donors() -> dict[str, tuple[str, int]]:
    """Instrument name (lower case) -> (donor .flp, channel iid), from FL's shipped FL 25+ projects."""
    found: dict[str, tuple[str, int]] = {}
    for p in sorted(glob.glob(os.path.join(FL_DATA, "**", "*.flp"), recursive=True)):
        try:
            f = Flp.load(p)
            _check_modern(f, p)
            blocks = _blocks(f)
        except Exception:
            continue
        for s, e in blocks:
            info = _block_info(f, s, e)
            key = (info["plugin"] or "").lower() if info["type"] == "instrument" else info["type"]
            if key and key not in found:
                found[key] = (p, info["iid"])
    return found


# ---- reads -----------------------------------------------------------------

def summary(project: str) -> dict:
    f = Flp.load(project)
    ppq = f.ppq()
    pats = {}
    for i in f.find(EV_PATTERN_NEW):
        num = f.events[i].value
        nxt = f.events[i + 1] if i + 1 < len(f.events) else None
        pats.setdefault(num, {"pattern": num, "name": "", "length_bars": None})
        if nxt and nxt.id == EV_PATTERN_NAME:
            pats[num]["name"] = nxt.data.decode("utf-16-le", "ignore").rstrip("\0")
        if nxt and nxt.id == EV_PATTERN_NOTES:
            pats[num]["length_bars"] = _pattern_bars(nxt.data, ppq)
    clips = []
    for i in f.find(EV_PLAYLIST):
        d = f.events[i].data
        for k in range(0, len(d) - len(d) % ITEM_SIZE, ITEM_SIZE):
            pos, _, idx, length, rv = struct.unpack_from("<IHHIH", d, k)
            pattern = idx > PATTERN_BASE
            clips.append({"kind": "pattern" if pattern else "audio", "ref": idx - PATTERN_BASE if pattern else idx,
                          "bar": round(pos / (4 * ppq) + 1, 3), "track": TRACKS - 1 - rv + 1,
                          "length_bars": round(length / (4 * ppq), 3)})
    return {"version": _version(f), "ppq": ppq, "tempo": f.tempo(),
            "channels": [_block_info(f, s, e) for s, e in _blocks(f)],
            "patterns": sorted(pats.values(), key=lambda p: p["pattern"]), "playlist": clips}


def _pattern_bars(notes: bytes, ppq: int) -> int:
    end = 0
    for k in range(0, len(notes) - len(notes) % NOTE_SIZE, NOTE_SIZE):
        pos, _, _, length = struct.unpack_from("<IHHI", notes, k)
        end = max(end, pos + length)
    return max(1, -(-end // (4 * ppq)))


# ---- writes ----------------------------------------------------------------

def _backup(project: str) -> None:
    shutil.copy2(project, project + ".bak")


def _insert_block(f: Flp, block: list[Event], name: str | None, sample: str | None, as_audio: bool) -> int:
    blocks = _blocks(f)
    iid = max((f.events[s].value for s, _ in blocks), default=-1) + 1
    block = [Event(e.id, bytes(e.data)) for e in block]
    block[0] = Event(EV_CHANNEL_NEW, struct.pack("<H", iid))
    if as_audio:
        for k, e in enumerate(block):
            if e.id == EV_CHANNEL_TYPE:
                block[k] = Event(EV_CHANNEL_TYPE, b"\x04")
    if sample is not None:
        k = next((k for k, e in enumerate(block) if e.id == EV_SAMPLE_PATH), None)
        if k is None:  # FL writes the sample path just before event 170 near the block end
            k = next((k for k, e in enumerate(block) if e.id == 170), len(block) - 1)
            block.insert(k, Event(EV_SAMPLE_PATH, b""))
        block[k] = Event(EV_SAMPLE_PATH, text(str(Path(sample).resolve())))
    if name is not None:
        k = next((k for k, e in enumerate(block) if e.id == EV_CHANNEL_NAME), None)
        if k is None:
            k = next(k for k, e in enumerate(block) if e.id == EV_PLUGIN_NAME) + 1
            block.insert(k, Event(EV_CHANNEL_NAME, b""))
        block[k] = Event(EV_CHANNEL_NAME, text(name))
    at = blocks[-1][1] if blocks else len(f.events)
    f.events[at:at] = block
    count = struct.unpack_from("<H", f.header, 10)[0] + 1  # FLhd channel count
    f.header = f.header[:10] + struct.pack("<H", count) + f.header[12:]
    return iid


def add_channel(project: str, instrument: str, name: str | None = None, sample: str | None = None) -> dict:
    f = Flp.load(project)
    _check_modern(f, project)
    key = instrument.strip().lower()
    as_audio = key in (AUDIO, "audio")
    donors = _donors()
    donor_key = AUDIO if as_audio else key
    if donor_key not in donors:
        raise ValueError(f"No donor for '{instrument}'. Available: {', '.join(sorted(donors))}")
    if as_audio and not sample:
        raise ValueError("An audio clip channel needs sample=<path to .wav>")
    dpath, diid = donors[donor_key]
    d = Flp.load(dpath)
    s, e = next((s, e) for s, e in _blocks(d) if d.events[s].value == diid)
    _backup(project)
    iid = _insert_block(f, d.events[s:e], name or (Path(sample).stem if sample else None), sample, as_audio)
    f.save(project)
    return {"project": project, "iid": iid, "instrument": instrument, "donor": os.path.basename(dpath),
            "note": "Reopen the project in FL. The instrument starts with the donor's preset; route it to a "
                    "mixer insert and pick a preset live if needed."}


def place_clips(project: str, clips: list[dict], tempo: float | None = None) -> dict:
    """clips: [{pattern: N | channel: iid, bar: 1-based, track: 1-based, length_bars?}]"""
    f = Flp.load(project)
    _check_modern(f, project)
    ppq, bar = f.ppq(), 4 * f.ppq()
    info = summary(project)
    pat_len = {p["pattern"]: p["length_bars"] or 1 for p in info["patterns"]}
    chans = {c["iid"]: c for c in info["channels"]}
    bpm = float(tempo or info["tempo"] or 140.0)
    pl = f.find(EV_PLAYLIST)
    if not pl:
        raise ValueError("No playlist event in this project")
    data = bytearray(f.events[pl[0]].data)
    next_id = max((struct.unpack_from("<I", data, k + 32)[0] for k in range(0, len(data), ITEM_SIZE)), default=0x100) + 1
    placed = []
    for c in clips:
        track = int(c.get("track", 1))
        if not 1 <= track <= TRACKS:
            raise ValueError(f"track must be 1..{TRACKS}")
        pos = round((float(c.get("bar", 1)) - 1) * bar)
        if "pattern" in c:
            num = int(c["pattern"])
            if num not in pat_len:
                raise ValueError(f"Pattern {num} does not exist; patterns: {sorted(pat_len)}")
            length = round(float(c.get("length_bars") or pat_len[num]) * bar)
            core = struct.pack("<IHHIHH", pos, PATTERN_BASE, PATTERN_BASE + num, length, TRACKS - track, 0)
            core += bytes.fromhex("7800400040648080") + b"\xff" * 8  # flags; whole pattern (no start/end offsets)
            trailer = struct.pack("<I", next_id) + b"\x00" * 28 + struct.pack("<d", 1.0) + b"\x00" * 8
        else:
            iid = int(c["channel"])
            ch = chans.get(iid)
            if not ch or ch["type"] != AUDIO:
                raise ValueError(f"Channel {iid} is not an audio clip channel (add one with flp_add_channel)")
            secs = _wav_seconds(ch["sample"]) if ch["sample"] else 4 * 60 / bpm
            length = round(float(c["length_bars"]) * bar) if c.get("length_bars") else round(secs * bpm / 60 * ppq)
            core = struct.pack("<IHHIHH", pos, PATTERN_BASE, iid, length, TRACKS - track, 0)
            core += bytes.fromhex("7800400040648080") + struct.pack("<ff", 0.0, length / ppq)  # offsets in beats
            trailer = (struct.pack("<I", next_id) + b"\x00" * 16 + struct.pack("<f", 1.0) + b"\x00" * 8
                       + struct.pack("<d", 1.0) + b"\x00" * 8)
        assert len(core) + len(trailer) == ITEM_SIZE
        data += core + trailer
        next_id += 1
        placed.append({**c, "start_tick": pos, "length_ticks": length})
    _backup(project)
    f.events[pl[0]] = Event(EV_PLAYLIST, bytes(data))
    f.save(project)
    return {"project": project, "placed": placed, "tempo_used": bpm}


def _wav_seconds(path: str) -> float:
    with closing(wave.open(path)) as w:
        return w.getnframes() / float(w.getframerate())


# ---- MCP registration ------------------------------------------------------

def register(mcp: Any) -> None:
    @mcp.tool()
    def flp_summary(project: str) -> dict:
        """Read an FL 2025/2026 .flp without opening FL: version, tempo, channels (iid, type, plugin, sample),
        patterns (number, name, length in bars) and every playlist clip (pattern/audio, bar, track, length).
        Works on files PyFLP cannot parse."""
        return summary(project)

    @mcp.tool()
    def flp_list_instruments() -> list[str]:
        """Instruments flp_add_channel can add (FLEX, FL Keys, Sytrus, 3x Osc, GMS, Harmor, ...), plus
        'audio clip'. Each is copied from a project FL Studio ships, so it arrives with that project's preset."""
        return sorted(_donors())

    @mcp.tool()
    def flp_add_channel(project: str, instrument: str, name: str | None = None, sample: str | None = None) -> dict:
        """Add a channel to an existing FL 2025/2026 project file: an instrument from flp_list_instruments, or
        instrument='audio clip' with sample=<.wav> for vocals or stems. FL must not have the project open; reopen
        it afterwards. Writes <project>.bak first. Returns the new channel's iid (use it in flp_place_clips)."""
        return add_channel(project, instrument, name, sample)

    @mcp.tool()
    def flp_place_clips(project: str, clips: list[dict], tempo: float | None = None) -> dict:
        """Place clips on the playlist of an existing FL 2025/2026 project file. clips: list of
        {"pattern": N, "bar": 1, "track": 1, "length_bars": optional} for pattern clips, or
        {"channel": iid, "bar": 1, "track": 2} for an audio clip channel (length from the .wav and tempo).
        Bars and tracks count from 1. FL must not have the project open. Writes <project>.bak first."""
        return place_clips(project, clips, tempo)
