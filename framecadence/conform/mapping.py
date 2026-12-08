"""Exact output-to-source address resolution for frames and repeated fields."""

from bisect import bisect_right
from dataclasses import dataclass, replace
from fractions import Fraction
from itertools import accumulate

from .project import step


@dataclass(frozen=True)
class Field:
    frame: int
    unit: int
    occurrence: int
    parity: str
    synthetic: bool = False
    scan_reel: str = ""
    scan_frame: int = -1
    rescanned: bool = False

    @property
    def scan_identity(self):
        return f"{self.scan_reel}/{self.scan_frame}"


@dataclass(frozen=True)
class Sample:
    output: int
    seconds: Fraction
    shot_id: str
    local: int
    reel_id: str
    cursor: Fraction
    frame: int
    fields: tuple[Field, ...]
    scan_reel: str = ""
    scan_frame: int = -1
    rescanned: bool = False

    @property
    def scan_identity(self):
        return f"{self.scan_reel}/{self.scan_frame}"


def field_at(reel, unit):
    """Resolve the ordered capture field. Frame and unit numbers are zero-based."""
    if not reel.cadence or not 0 <= unit < reel.units:
        raise ValueError("Field index outside the source reel.")
    prefix = (0, *accumulate(reel.cadence))
    cycle, remainder = divmod(unit, prefix[-1])
    cell = bisect_right(prefix, remainder) - 1
    frame = cycle * len(reel.cadence) + cell
    parity = reel.first
    if unit % 2:
        parity = "bottom" if parity == "top" else "top"
    return Field(frame, unit, remainder - prefix[cell] + 1, parity, scan_reel=reel.id, scan_frame=frame)


def resolved(project, frame):
    """Map one original film frame to the reel and frame actually used for its scan."""
    reel, scan_frame, rescanned = project.effective(frame.scan_reel, frame.frame)
    if not rescanned:
        return frame
    return replace(frame, scan_reel=reel.id, scan_frame=scan_frame, rescanned=True)


class Timeline:
    def __init__(self, project):
        self.project = project
        self.boundaries = (0, *accumulate(shot.length for shot in project.shots))
        self.by_shot = dict(zip((shot.id for shot in project.shots), self.boundaries))
        self.cuts = self.boundaries[1:-1]

    def sample(self, number):
        if not 0 <= number < self.boundaries[-1]:
            raise ValueError("Program frame outside the cut list.")
        index = bisect_right(self.boundaries, number) - 1
        shot = self.project.shots[index]
        reel = self.project.reel(shot.reel_id)
        local = number - self.boundaries[index]
        cursor = shot.start + local * step(self.project, shot)
        unit = int(cursor)
        if reel.cadence:
            first = field_at(reel, unit)
            if unit + 1 < reel.units:
                second = field_at(reel, unit + 1)
            else:
                opposite = "bottom" if first.parity == "top" else "top"
                second = Field(first.frame, first.unit, first.occurrence, opposite, synthetic=True,
                               scan_reel=first.scan_reel, scan_frame=first.scan_frame)
            repaired = (resolved(self.project, first), resolved(self.project, second))
            frame, fields = first.frame, repaired
            scan_reel = repaired[0].scan_reel
            scan_frame = repaired[0].scan_frame
            rescanned = any(item.rescanned for item in repaired)
        else:
            frame, fields = unit, ()
            mapped = resolved(self.project, Field(frame, unit, 1, "top", scan_reel=reel.id, scan_frame=frame))
            scan_reel, scan_frame, rescanned = mapped.scan_reel, mapped.scan_frame, mapped.rescanned
        return Sample(number, number / self.project.fps, shot.id, local, reel.id,
                      cursor, frame, fields, scan_reel, scan_frame, rescanned)

    def shot_status(self, shot_id):
        """Count original film frames reached by one shot and how many use a new scan."""
        shot = self.project.shot(shot_id)
        reel = self.project.reel(shot.reel_id)
        last = shot.start + (shot.length - 1) * step(self.project, shot)
        if reel.cadence:
            frames, unit = [], int(shot.start)
            while unit < min(int(last) + 2, reel.units):
                frames.append(field_at(reel, unit).frame)
                unit += 1
        else:
            frames = list(range(int(shot.start), min(int(last) + 1, reel.frames)))
        distinct = tuple(dict.fromkeys(frames))
        mapped = sum(1 for frame in distinct if self.project.rescan(reel.id, frame) is not None)
        return mapped, len(distinct) - mapped
