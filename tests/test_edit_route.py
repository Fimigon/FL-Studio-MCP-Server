"""Self-check for Route D on a copy of a project FL Studio ships. Run: python tests/test_edit_route.py"""
import shutil
import struct
import sys
import tempfile
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fl_studio_mcp.flp_raw import Flp  # noqa: E402
from fl_studio_mcp.routes import edit_route as er  # noqa: E402

DEMO = Path(er.FL_DATA) / "Demo projects" / "Demo songs" / "LeriQ - SHINE.flp"


def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    proj = tmp / "song.flp"
    shutil.copy(DEMO, proj)
    proj.chmod(0o666)  # files under Program Files are read-only

    # unchanged file round-trips byte for byte
    f = Flp.load(proj)
    f.save(tmp / "rt.flp")
    assert (tmp / "rt.flp").read_bytes() == proj.read_bytes(), "raw round-trip changed bytes"

    before = er.summary(str(proj))
    assert before["playlist"], "demo should have playlist clips"
    n_chan, n_clips = len(before["channels"]), len(before["playlist"])
    assert all(1 <= c["track"] <= er.TRACKS for c in before["playlist"])

    # instrument
    r = er.add_channel(str(proj), "FLEX", name="Lead")
    s = er.summary(str(proj))
    assert len(s["channels"]) == n_chan + 1 and s["channels"][-1]["plugin"] == "FLEX" and s["channels"][-1]["name"] == "Lead"
    assert struct.unpack_from("<H", Flp.load(proj).header, 10)[0] == n_chan + 1, "header channel count"

    # audio clip channel from a 2-second wav
    wav = tmp / "vocals.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(44100); w.writeframes(b"\0\0" * 88200)
    a = er.add_channel(str(proj), "audio clip", sample=str(wav))
    s = er.summary(str(proj))
    assert s["channels"][-1]["type"] == "audio clip" and s["channels"][-1]["sample"].endswith("vocals.wav")

    # place a pattern clip and the audio clip
    pat = s["patterns"][0]["pattern"]
    er.place_clips(str(proj), [{"pattern": pat, "bar": 9, "track": 3}, {"channel": a["iid"], "bar": 1, "track": 7}], tempo=120)
    s = er.summary(str(proj))
    assert len(s["playlist"]) == n_clips + 2
    p, au = s["playlist"][-2], s["playlist"][-1]
    assert p == {**p, "kind": "pattern", "ref": pat, "bar": 9.0, "track": 3}, p
    assert au["kind"] == "audio" and au["ref"] == a["iid"] and au["track"] == 7 and au["length_bars"] == 1.0, au  # 2 s at 120 BPM = 1 bar
    assert (tmp / "song.flp.bak").exists()
    print("edit_route self-check passed:", r["iid"], a["iid"], tmp)


if __name__ == "__main__":
    main()
