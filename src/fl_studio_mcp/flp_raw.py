"""Raw FL Studio .flp event stream: read, edit and write without PyFLP.

PyFLP mis-sizes events in files saved by FL 2025+, so editing goes through this
module instead. An .flp is a 'FLhd' header chunk and a 'FLdt' data chunk; the
data chunk is a flat list of events. Event id ranges fix the payload size:
0-63 one byte, 64-127 two bytes, 128-191 four bytes, 192-255 a varint length
followed by that many bytes.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

# Event ids used here (names follow PyFLP's enums).
EV_CHANNEL_TYPE = 21      # u8: 0 sampler, 2 generator plugin, 4 audio clip
EV_CHANNEL_NEW = 64       # u16: channel iid, starts a channel block
EV_PATTERN_NEW = 65       # u16: pattern number, starts a pattern block
EV_ARRANGEMENT_NEW = 99   # u16: arrangement index, starts an arrangement block
EV_TEMPO = 156            # u32: BPM * 1000
EV_SAMPLE_PATH = 196      # text: channel sample path (UTF-16LE)
EV_PLUGIN_NAME = 201      # text: default plugin name
EV_CHANNEL_NAME = 203     # text: display name
EV_PLAYLIST = 233         # bytes: playlist items of the current arrangement

PATTERN_BASE = 20480      # playlist item_index above this is a pattern, below it a channel


@dataclass
class Event:
    id: int
    data: bytes  # payload only: 1/2/4 bytes for fixed events, raw bytes for variable ones

    @property
    def value(self) -> int:
        return int.from_bytes(self.data, "little")


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    n = shift = 0
    while True:
        b = buf[pos]
        pos += 1
        n |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return n, pos


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


class Flp:
    def __init__(self, header: bytes, events: list[Event]):
        self.header = header  # the full FLhd chunk, kept verbatim
        self.events = events

    @classmethod
    def load(cls, path: str | Path) -> "Flp":
        buf = Path(path).read_bytes()
        if buf[:4] != b"FLhd":
            raise ValueError(f"{path} is not an FL Studio project (no FLhd header)")
        hlen = struct.unpack_from("<I", buf, 4)[0]
        header = buf[:8 + hlen]
        pos = 8 + hlen
        if buf[pos:pos + 4] != b"FLdt":
            raise ValueError(f"{path}: FLdt chunk missing")
        end = pos + 8 + struct.unpack_from("<I", buf, pos + 4)[0]
        pos += 8
        events = []
        while pos < end:
            eid = buf[pos]
            pos += 1
            if eid < 64:
                size = 1
            elif eid < 128:
                size = 2
            elif eid < 192:
                size = 4
            else:
                size, pos = _read_varint(buf, pos)
            events.append(Event(eid, buf[pos:pos + size]))
            pos += size
        return cls(header, events)

    def save(self, path: str | Path) -> None:
        body = bytearray()
        for e in self.events:
            body.append(e.id)
            if e.id >= 192:
                body += _varint(len(e.data))
            body += e.data
        Path(path).write_bytes(self.header + b"FLdt" + struct.pack("<I", len(body)) + body)

    # ---- queries ---------------------------------------------------------

    def find(self, eid: int) -> list[int]:
        return [i for i, e in enumerate(self.events) if e.id == eid]

    def ppq(self) -> int:
        return struct.unpack_from("<H", self.header, 12)[0]  # FLhd: format u16, channels u16, ppq u16

    def channel_blocks(self) -> list[tuple[int, int]]:
        """(start, end) event index ranges, one per channel, in rack order."""
        starts = self.find(EV_CHANNEL_NEW)
        stops = starts[1:] + [self._first_after(starts[-1], (EV_ARRANGEMENT_NEW,)) if starts else 0]
        return list(zip(starts, stops))

    def _first_after(self, i: int, ids: tuple[int, ...]) -> int:
        for j in range(i + 1, len(self.events)):
            if self.events[j].id in ids:
                return j
        return len(self.events)

    def tempo(self) -> float | None:
        idx = self.find(EV_TEMPO)
        return self.events[idx[0]].value / 1000 if idx else None

    def playlist_events(self) -> list[int]:
        return self.find(EV_PLAYLIST)


def text(s: str) -> bytes:
    """FL's UTF-16LE, NUL-terminated text payload."""
    return (s + "\0").encode("utf-16-le")
