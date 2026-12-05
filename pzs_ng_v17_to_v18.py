#!/usr/bin/env python3
"""
Experimental pzs-ng v17 -> v18 racedata converter.

WHY THIS EXISTS
  pzs-ng versions its on-disk cache with the shared sfv_version value.
  v17 was current from 2007-02-08 (commit c986e80e) until 2026-02-05
  (commit 16e13cae).  v18 changed RACEDATA.start_time from time_t to
  struct timeval (commit e063e3da), growing each record from 392 to
  400 bytes on 64-bit builds (and from 388 to 400 for older 32-bit
  builds that used 64-bit off_t).  Upstream's UPDATING file says to
  delete ftp-data/pzs-ng/* when this happens, which discards race and
  statistics history.  This script upgrades the cache records in place
  instead: it inserts/extends the timeval fields and bumps the 32-byte
  headdata version, preserving the statistics.

  This is unofficial and experimental.  Use only on a complete,
  quiescent COPY of the pzs-ng storage tree.

IMPORTANT
  - Default mode is READ-ONLY for the cache (dry run).  A full report
    log is written to the current directory unless --no-log-errors is
    given.
  - Use only on a COMPLETE, QUIESCENT COPY of ftp-data/pzs-ng.
  - Upstream explicitly recommends removing the cache when the shared
    sfv_version changes.
  - Assumes Linux, little-endian, 64-bit Python, NAMEMAX=256, and that
    source records were written with 64-bit off_t.  Supported record
    layouts: v17 392-byte (64-bit time_t), v17 388-byte (32-bit
    time_t), v18 392-byte (32-bit timeval), and v18 400-byte (current).
  - Original files are retained outside the cache root by default; use
    --backup-dir to choose another location.
  - --root defaults to /glftpd/ftp-data/pzs-ng for dry runs; --apply
    requires an explicit --root so the target copy is chosen on purpose.
  - Use --diagnose-layout on a copy first to confirm the detected record
    layout before running --apply.
"""

import argparse
import errno
import os
import platform
import shutil
import struct
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_ROOT = Path("/glftpd/ftp-data/pzs-ng")
OLD_VERSION = 17
NEW_VERSION = 18
HEADER_SIZE = 32
V17_RECORD_SIZE_64 = 392
V17_RECORD_SIZE_32 = 388
V18_RECORD_SIZE_64 = 400
V18_RECORD_SIZE_32 = 392
NEW_RECORD_SIZE = V18_RECORD_SIZE_64

V17_LAYOUT_LABELS = {
    V17_RECORD_SIZE_64: "64-bit time_t",
    V17_RECORD_SIZE_32: "32-bit time_t",
    V18_RECORD_SIZE_64: "already converted",
}
V18_LAYOUT_LABELS = {
    V18_RECORD_SIZE_64: "64-bit timeval",
    V18_RECORD_SIZE_32: "32-bit timeval",
}

ERROR_CATEGORIES = {
    "headdata": "headdata unreadable, wrong size, or not a regular file",
    "version": "unexpected headdata version",
    "racedata-type": "racedata is not a regular, non-symlink file",
    "record-size": "racedata size matches no known record layout",
    "ambiguous-layout": "racedata size is ambiguous between record layouts",
    "changed": "racedata changed while being read",
    "ownership": "cannot preserve file ownership",
    "io": "I/O or permission error",
    "other": "unexpected error",
}
ERROR_HINTS = {
    "headdata": "check that the file exists and is exactly 32 bytes",
    "version": "only headdata versions 17 and 18 are supported; leave these alone",
    "racedata-type": "remove symlinks or restore the real racedata file",
    "record-size": "likely corrupt/truncated racedata or an unsupported ABI/build; inspect the file",
    "ambiguous-layout": "inspect a record; for v17 files use --v17-layout 388 or --v17-layout 392",
    "changed": "ensure pzs-ng is stopped and the cache is quiescent",
    "ownership": "run as root or make the cache owned by the invoking user",
    "io": "check permissions, free space, and filesystem health",
    "other": "inspect the message",
}


class Problem(Exception):
    def __init__(self, category, message):
        super().__init__(message)
        self.category = category


def check_platform():
    if sys.byteorder != "little":
        raise SystemExit("ERROR: this script currently supports little-endian systems only.")
    if struct.calcsize("l") != 8 or struct.calcsize("q") != 8:
        raise SystemExit("ERROR: expected 64-bit long and 64-bit long long.")
    if struct.calcsize("P") != 8:
        raise SystemExit("ERROR: expected a 64-bit process.")
    if platform.system() != "Linux":
        raise SystemExit("ERROR: this script is intended for Linux.")


def read_header(path):
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise Problem("io", f"cannot read headdata: {exc}") from exc
    if len(data) != HEADER_SIZE:
        raise Problem(
            "headdata",
            f"headdata size is {len(data)}, expected exactly {HEADER_SIZE}",
        )
    version = struct.unpack_from("<I", data, 0)[0]
    return data, version


VALID_STATUSES = frozenset((0, 1, 2, 252, 253, 254, 255))


def record_plausibility_score(record, version, layout):
    """Score how much a record looks like the given version/layout."""
    if len(record) != layout:
        return -1
    try:
        if version == OLD_VERSION and layout == V17_RECORD_SIZE_64:
            timestamp = struct.unpack_from("<q", record, 16)[0]
            usec = None
            status = record[24]
            fname_offset = 26
        elif version == OLD_VERSION and layout == V17_RECORD_SIZE_32:
            timestamp = struct.unpack_from("<i", record, 16)[0]
            usec = None
            status = record[20]
            fname_offset = 22
        elif layout == V18_RECORD_SIZE_64:
            # 400-byte layout: used by v18 and by already-converted v17
            # records.  This branch is version-independent on purpose.
            timestamp = struct.unpack_from("<q", record, 16)[0]
            usec = struct.unpack_from("<q", record, 24)[0]
            status = record[32]
            fname_offset = 34
        elif version == NEW_VERSION and layout == V18_RECORD_SIZE_32:
            timestamp = struct.unpack_from("<i", record, 16)[0]
            usec = struct.unpack_from("<i", record, 20)[0]
            status = record[24]
            fname_offset = 26
        else:
            return -1
    except (IndexError, struct.error):
        return -1

    score = 0
    if status in VALID_STATUSES:
        score += 2
    if 0 <= timestamp < 4102444800:
        score += 2
    if usec is None or 0 <= usec < 10000000:
        score += 1
    name_bytes = record[fname_offset:fname_offset + 256].split(b"\x00", 1)[0]
    if name_bytes and all(byte >= 0x20 and byte != 0x7F for byte in name_bytes):
        score += 2
    return score


def choose_layout(path, size, candidates, version):
    if len(candidates) == 1:
        return candidates[0]
    try:
        with open(path, "rb") as handle:
            sample = handle.read(max(candidates))
    except OSError as exc:
        raise Problem("io", f"cannot read racedata: {exc}") from exc

    scored = [
        (record_plausibility_score(sample[:record_size], version, record_size), record_size)
        for record_size in candidates
    ]
    best_score = max(score for score, _ in scored)
    winners = [record_size for score, record_size in scored if score == best_score]
    if best_score <= 0 or len(winners) != 1:
        known = ", ".join(str(rs) for rs in candidates)
        raise Problem(
            "ambiguous-layout",
            f"size {size} is divisible by multiple record sizes ({known}) "
            f"and a sample record does not identify the correct one",
        )
    return winners[0]


def inspect_racedata(path, record_sizes, version):
    """Return (kind, record_count, record_size) for a racedata file.

    kind is one of "missing", "empty", or "records".  record_size is None
    for the first two.  Ambiguous or unknown sizes raise Problem.
    """
    if not os.path.lexists(path):
        return "missing", 0, None
    if path.is_symlink() or not path.is_file():
        raise Problem("racedata-type", "racedata is not a regular, non-symlink file")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise Problem("io", f"cannot stat racedata: {exc}") from exc
    if size == 0:
        return "empty", 0, None

    candidates = [rs for rs in record_sizes if size % rs == 0]
    if not candidates:
        known = ", ".join(str(rs) for rs in record_sizes)
        raise Problem(
            "record-size",
            f"size {size} is not divisible by known record sizes {known}",
        )
    record_size = choose_layout(path, size, candidates, version)
    return "records", size // record_size, record_size


def extend_i32_to_i64(raw):
    if len(raw) != 4:
        raise Problem("other", "internal error: expected a 4-byte field")
    return struct.pack("<q", struct.unpack("<i", raw)[0])


def convert_v17_record(old, layout):
    if layout == V17_RECORD_SIZE_64:
        if len(old) != V17_RECORD_SIZE_64:
            raise Problem("other", "internal error: unexpected 392-byte record length")
        return old[:24] + (b"\x00" * 8) + old[24:]
    if layout == V17_RECORD_SIZE_32:
        if len(old) != V17_RECORD_SIZE_32:
            raise Problem("other", "internal error: unexpected 388-byte record length")
        return old[:16] + extend_i32_to_i64(old[16:20]) + (b"\x00" * 8) + old[20:]
    raise Problem("other", f"internal error: unsupported v17 record size {layout}")


def convert_v18_record(old, layout):
    if layout != V18_RECORD_SIZE_32:
        raise Problem("other", f"internal error: unsupported v18 record size {layout}")
    if len(old) != V18_RECORD_SIZE_32:
        raise Problem("other", "internal error: unexpected 392-byte v18 record length")
    return (
        old[:16]
        + extend_i32_to_i64(old[16:20])
        + extend_i32_to_i64(old[20:24])
        + old[24:]
    )


def convert_records(data, layout, version):
    new_size = NEW_RECORD_SIZE
    if len(data) % layout:
        raise Problem("changed", "racedata changed while being read; aborting this directory")
    out = bytearray()
    converter = convert_v17_record if version == OLD_VERSION else convert_v18_record
    for offset in range(0, len(data), layout):
        out.extend(converter(data[offset:offset + layout], layout))
    if len(out) != (len(data) // layout) * new_size:
        raise Problem("other", "internal converted-size verification failed")
    return bytes(out)


def atomic_write(path, data, mode, uid=None, gid=None):
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.pzs-migrate-", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if uid is not None and gid is not None:
            temp_stat = temp_path.stat()
            if (temp_stat.st_uid, temp_stat.st_gid) != (uid, gid):
                try:
                    os.chown(temp_path, uid, gid)
                except PermissionError as exc:
                    raise Problem(
                        "ownership",
                        f"cannot preserve ownership {uid}:{gid} on {path}; run as root",
                    ) from exc
        if path.exists():
            try:
                # Preserve ACLs/xattrs and timestamps when the filesystem allows it.
                shutil.copystat(path, temp_path)
            except OSError:
                pass
        os.chmod(temp_path, mode)
        os.replace(temp_path, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise


def backup_location(backup_root, root, directory, name, suffix):
    return backup_root / directory.relative_to(root) / (name + suffix)


def backup_once(path, backup_path):
    if os.path.lexists(backup_path):
        # Do not overwrite an earlier recovery copy.
        return backup_path
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(path, backup_path)
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EPERM, errno.EMLINK, errno.ENOTSUP):
            raise
        # Hard links are not always possible; fall back to a metadata-preserving copy.
        shutil.copy2(path, backup_path)
    return backup_path


def ensure_matching_backup(source_path, backup_path):
    """Make sure an existing backup belongs to the file about to be converted.

    A stale backup must not be left in place as the recovery copy: if the
    process is interrupted after replacing racedata but before updating
    headdata, the next run would restore the wrong original.  Rename a
    mismatching backup aside instead of overwriting it.
    """
    if not os.path.lexists(backup_path):
        return None
    try:
        same = backup_path.read_bytes() == source_path.read_bytes()
    except OSError:
        same = False
    if same:
        return None

    stamp = time.strftime("%Y%m%d-%H%M%S")
    stale = backup_path.with_name(backup_path.name + f".stale-{stamp}")
    counter = 1
    while os.path.lexists(stale):
        stale = backup_path.with_name(backup_path.name + f".stale-{stamp}-{counter}")
        counter += 1
    os.replace(backup_path, stale)
    return f"moved stale backup {backup_path} to {stale}"


class Progress:
    """Dependency-free progress display; one updating line on a TTY."""

    def __init__(self, total, enabled=False, width=30):
        self.total = total
        self.enabled = enabled
        self.width = width
        self.started = time.monotonic()
        self.last_draw = 0.0
        self.tty = sys.stderr.isatty()
        self.previous_length = 0

    @staticmethod
    def duration(seconds):
        seconds = max(0, int(seconds))
        hours, rem = divmod(seconds, 3600)
        minutes, seconds = divmod(rem, 60)
        if hours:
            return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:02d}:{seconds:02d}"

    def update(self, current):
        if not self.enabled:
            return

        now = time.monotonic()
        interval = 0.2 if self.tty else 5.0
        if current < self.total and now - self.last_draw < interval:
            return
        self.last_draw = now

        elapsed = max(now - self.started, 0.001)
        rate = current / elapsed
        percent = 100.0 if self.total == 0 else current * 100.0 / self.total

        if self.total == 0:
            filled = self.width
        else:
            # Round upward so the bar visibly moves from the first directories.
            filled = min(self.width, (self.width * current + self.total - 1) // self.total)

        bar = "=" * max(0, filled - 1)
        if filled:
            bar += ">"
        bar += " " * (self.width - filled)

        eta_seconds = 0 if current >= self.total or rate <= 0 else (self.total - current) / rate
        rate_text = f"{rate:,.0f} dirs/s" if rate >= 1000 else f"{rate:,.1f} dirs/s"

        line = (
            f"[{bar}] {percent:6.2f}%  "
            f"{current:,}/{self.total:,} dirs  "
            f"{rate_text}  "
            f"elapsed {self.duration(elapsed)}  "
            f"ETA {self.duration(eta_seconds)}"
        )

        if self.tty:
            # Use a real carriage return, and clear any leftover characters
            # when a later status line is shorter than the previous one.
            padded = line.ljust(self.previous_length)
            sys.stderr.write("\r" + padded)
            sys.stderr.flush()
            self.previous_length = len(line)
        else:
            # When redirected to a log/file, emit occasional readable lines.
            print(line, file=sys.stderr, flush=True)

    def finish(self):
        if self.enabled and self.tty:
            sys.stderr.write("\n")
            sys.stderr.flush()


def find_candidate_directories(walk_root, only_dir):
    """Yield directories containing headdata; do not follow symlinked dirs."""
    for current, dirs, files in os.walk(walk_root, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(current) / d).is_symlink()]
        if only_dir is not None:
            dirs[:] = []
        if "headdata" in files:
            yield Path(current)


def cstring(raw):
    return raw.split(b"\x00", 1)[0].decode("utf-8", "replace")


def read_first_record(path, record_size):
    try:
        with open(path, "rb") as handle:
            data = handle.read(record_size)
    except OSError as exc:
        raise Problem("io", f"cannot read racedata: {exc}") from exc
    if len(data) != record_size:
        raise Problem("changed", "racedata changed while being read")
    return data


def format_time(value):
    try:
        rendered = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(value))
        return f"{value} ({rendered} UTC)"
    except (OverflowError, OSError, ValueError):
        return str(value)


def describe_record(rec, version, layout):
    lines = []
    crc = struct.unpack_from("<I", rec, 0)[0]
    speed = struct.unpack_from("<I", rec, 4)[0]
    size = struct.unpack_from("<q", rec, 8)[0]
    lines.append(f"  crc32={crc:08x} speed={speed} size={size}")

    if version == OLD_VERSION and layout == V17_RECORD_SIZE_32:
        time32 = struct.unpack_from("<i", rec, 16)[0]
        size32 = struct.unpack_from("<i", rec, 8)[0]
        time64 = struct.unpack_from("<q", rec, 12)[0]
        lines.append(f"  candidate A (off_t 64-bit, time_t 32-bit): time={format_time(time32)}")
        lines.append(f"  candidate B (off_t 32-bit, time_t 64-bit): size={size32} time={format_time(time64)}")
        lines.append("  script uses candidate A (zipscript Makefile forces 64-bit off_t)")
        status = rec[20]
        fname = cstring(rec[22:22 + 256])
        uname = cstring(rec[278:278 + 24])
        group = cstring(rec[302:302 + 24])
    elif version == OLD_VERSION and layout == V17_RECORD_SIZE_64:
        timestamp = struct.unpack_from("<q", rec, 16)[0]
        lines.append(f"  time_t={format_time(timestamp)}")
        status = rec[24]
        fname = cstring(rec[26:26 + 256])
        uname = cstring(rec[282:282 + 24])
        group = cstring(rec[306:306 + 24])
    elif version == NEW_VERSION and layout == V18_RECORD_SIZE_32:
        tv_sec = struct.unpack_from("<i", rec, 16)[0]
        tv_usec = struct.unpack_from("<i", rec, 20)[0]
        lines.append(f"  tv_sec={format_time(tv_sec)} tv_usec={tv_usec}")
        status = rec[24]
        fname = cstring(rec[26:26 + 256])
        uname = cstring(rec[282:282 + 24])
        group = cstring(rec[306:306 + 24])
    elif layout == V18_RECORD_SIZE_64:
        # The 400-byte layout is shared by v18 and by already-converted v17
        # records, so this branch intentionally does not check the version.
        tv_sec = struct.unpack_from("<q", rec, 16)[0]
        tv_usec = struct.unpack_from("<q", rec, 24)[0]
        lines.append(f"  tv_sec={format_time(tv_sec)} tv_usec={tv_usec}")
        status = rec[32]
        fname = cstring(rec[34:34 + 256])
        uname = cstring(rec[290:290 + 24])
        group = cstring(rec[314:314 + 24])
    else:
        lines.append(f"  unsupported version/layout combination: v{version}/{layout}")
        return lines

    lines.append(f"  status={status} fname={fname!r} uname={uname!r} group={group!r}")
    return lines


def v17_record_sizes(args):
    if args.v17_layout == "388":
        return (V17_RECORD_SIZE_32,)
    if args.v17_layout == "392":
        return (V17_RECORD_SIZE_64,)
    return (V17_RECORD_SIZE_64, V17_RECORD_SIZE_32, V18_RECORD_SIZE_64)





def new_log_path():
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = Path.cwd() / f"pzs-race-report-{stamp}.log"
    counter = 1
    while path.exists():
        path = Path.cwd() / f"pzs-race-report-{stamp}-{counter}.log"
        counter += 1
    return path


def summary_section(args, counts, v17_files, v17_records, v18_files, v18_records, total_dirs):
    lines = [
        "",
        "Summary",
        "=======",
        f"Directories found: {total_dirs:,}",
        "",
        f"v17 headdata directories: {counts['v17_dirs']:,}",
    ]
    for size in (V17_RECORD_SIZE_64, V17_RECORD_SIZE_32):
        lines.append(
            f"  {size}-byte records ({V17_LAYOUT_LABELS[size]}): "
            f"{v17_files[size]:,} files, {v17_records[size]:,} records"
        )
    if v17_files.get(V18_RECORD_SIZE_64):
        lines.append(
            f"  {V18_RECORD_SIZE_64}-byte records (already converted): "
            f"{v17_files[V18_RECORD_SIZE_64]:,} files, "
            f"{v17_records[V18_RECORD_SIZE_64]:,} records"
        )
    lines.append(f"  empty racedata: {counts['v17_empty']:,}")
    lines.append(f"  missing racedata: {counts['v17_missing']:,} (no file; nothing to convert)")
    lines += [
        "",
        f"v18 headdata directories: {counts['v18_dirs']:,}",
        f"  {V18_RECORD_SIZE_64}-byte records ({V18_LAYOUT_LABELS[V18_RECORD_SIZE_64]}): "
        f"{v18_files[V18_RECORD_SIZE_64]:,} files, "
        f"{v18_records[V18_RECORD_SIZE_64]:,} records",
        f"  {V18_RECORD_SIZE_32}-byte records ({V18_LAYOUT_LABELS[V18_RECORD_SIZE_32]}): "
        f"{v18_files[V18_RECORD_SIZE_32]:,} files, "
        f"{v18_records[V18_RECORD_SIZE_32]:,} records",
        f"  empty racedata: {counts['v18_empty']:,}",
        f"  missing racedata: {counts['v18_missing']:,} (no file; nothing to convert)",
        "",
        f"other headdata versions: {counts['other_versions']:,} (listed under problems)",
        "",
        "Conversion",
        "----------",
    ]
    if args.apply:
        lines.append(f"  v17 directories converted: {counts['v17_converted']:,}")
        lines.append(f"  v18 392-byte files converted: {counts['v18_converted']:,}")
        lines.append(f"  headdata files updated: {counts['headers_updated']:,}")
        lines.append(f"  skipped (missing racedata): {counts['skipped_missing']:,}")
    else:
        lines.append(f"  v17 directories that would be converted: {counts['v17_to_convert']:,}")
        lines.append(f"  v18 392-byte files that would be converted: {counts['v18_to_convert']:,}")
        lines.append(
            f"  directories with missing racedata (left untouched): "
            f"{counts['v17_missing'] + counts['v18_missing']:,}"
        )
    lines.append(f"  errors: {counts['errors']:,}")
    return lines


def explanation_section(args):
    lines = [
        "",
        "What the counts mean",
        "--------------------",
        "  v17/v18 'empty'   : racedata exists but is 0 bytes; valid, nothing to convert.",
        "  v17/v18 'missing' : headdata exists but there is no racedata file.",
        "                      Informational: nothing to convert. A large number may",
        "                      mean the cache was cleaned or the copy is incomplete.",
        "  other versions    : headdata is neither 17 nor 18; left untouched.",
        "  errors            : directories that could not be inspected or converted.",
        "                      They are grouped by cause; no cache files were changed.",
    ]
    if not args.apply:
        lines.append(
            "  dry run           : cache files are untouched. Only the report log is written."
        )
    return lines


def path_section(title, entries_by_version, full):
    lines = ["", title, "-" * len(title)]
    for version in (OLD_VERSION, NEW_VERSION):
        entries = entries_by_version[version]
        lines.append(f"v{version}: {len(entries):,}")
        if not entries:
            lines.append("  (none)")
            continue
        limit = len(entries) if full else 3
        for entry in entries[:limit]:
            lines.append(f"  {entry}")
        if len(entries) > limit:
            lines.append(f"  ... {len(entries) - limit:,} more (see the report log)")
    return lines


def error_section(errors, full):
    if not errors:
        return ["", "Problems by cause", "-----------------", "None."]
    groups = {}
    for category, path, message in errors:
        groups.setdefault(category, []).append((path, message))
    lines = ["", "Problems by cause", "-----------------"]
    for category, items in groups.items():
        lines.append(
            f"{category}: {len(items):,} - "
            f"{ERROR_CATEGORIES.get(category, category)}"
        )
        hint = ERROR_HINTS.get(category)
        if hint:
            lines.append(f"  hint: {hint}")
        limit = len(items) if full else 5
        for path, message in items[:limit]:
            lines.append(f"  {path}: {message}")
        if len(items) > limit:
            lines.append(f"  ... {len(items) - limit:,} more (see the report log)")
    return lines


def notes_section(notes, full):
    if not notes:
        return []
    limit = len(notes) if full else 10
    lines = ["", "Notes", "-----"]
    lines.extend(f"  {note}" for note in notes[:limit])
    if len(notes) > limit:
        lines.append(f"  ... {len(notes) - limit:,} more (see the report log)")
    return lines


def main():
    parser = argparse.ArgumentParser(
        description="Dry-run or apply an experimental pzs-ng v17->v18 cache conversion."
    )
    parser.add_argument(
        "--root",
        help="full path to the pzs-ng storage directory (zsconfig 'storage'), "
             f"e.g. {DEFAULT_ROOT}; not the glftpd root. "
             f"Default for dry runs: {DEFAULT_ROOT}",
    )
    parser.add_argument("--apply", action="store_true",
                        help="perform conversion; without this option the script is read-only")
    parser.add_argument("--i-understand", action="store_true",
                        help="required with --apply to acknowledge this is unsupported")
    parser.add_argument("--limit", type=int, default=0,
                        help="stop after this many v17 directories (0 = all; useful for testing)")
    parser.add_argument("--only-dir",
                        help="process exactly one directory containing headdata; "
                             "path may be absolute or relative to --root")
    parser.add_argument("--list-empty", action="store_true",
                        help="list all empty racedata directories, separated by v17/v18")
    parser.add_argument("--list-missing", action="store_true",
                        help="list all directories missing racedata, separated by v17/v18")
    parser.add_argument("--list-errors", action="store_true",
                        help="print all errors (the report log always contains them)")
    parser.add_argument("--no-backup", action="store_true",
                        help="do not retain original racedata/headdata files when applying")
    parser.add_argument("--backup-dir",
                        help="directory for retained originals; must be outside --root "
                             "(default: <root>.pzs-v17-backups next to the cache root)")
    parser.add_argument("--v17-layout", choices=("auto", "388", "392"), default="auto",
                        help="force the v17 record layout when the size is ambiguous "
                             "(default: auto)")
    parser.add_argument("--diagnose-layout", action="store_true",
                        help="print a sampled record for each detected layout and exit "
                             "(read-only; cannot be combined with --apply)")
    parser.add_argument("--no-log-errors", dest="log_errors", action="store_false",
                        help="do not write the full report log")
    progress = parser.add_mutually_exclusive_group()
    progress.add_argument("--progress", dest="progress", action="store_true",
                          help="show a progress bar, throughput and ETA on stderr (default)")
    progress.add_argument("--no-progress", dest="progress", action="store_false",
                          help="disable progress output")
    parser.set_defaults(progress=True, log_errors=True)
    args = parser.parse_args()

    if args.apply and not args.i_understand:
        parser.error("--apply requires --i-understand")
    if args.apply and args.diagnose_layout:
        parser.error("--diagnose-layout is read-only and cannot be combined with --apply")
    if args.apply and args.root is None:
        parser.error(
            "--apply requires an explicit --root (point it at a disposable copy); "
            f"the dry-run default is {DEFAULT_ROOT}"
        )
    if args.limit < 0:
        parser.error("--limit must be zero or greater")
    check_platform()

    root = Path(args.root if args.root is not None else DEFAULT_ROOT).resolve()
    if not root.is_dir():
        raise SystemExit(
            f"ERROR: root is not a directory: {root}\n"
            f"Hint: point --root at the pzs-ng storage directory "
            f"(zsconfig 'storage', e.g. {DEFAULT_ROOT})."
        )

    glroot_storage = root / "ftp-data" / "pzs-ng"
    if glroot_storage.is_dir() and glroot_storage != root:
        print(
            f"WARNING: {root} looks like the glftpd root; the pzs-ng cache appears "
            f"to be at {glroot_storage}.",
            file=sys.stderr,
        )

    if args.backup_dir:
        backup_root = Path(args.backup_dir).resolve()
    else:
        backup_root = root.with_name(root.name + ".pzs-v17-backups")
    if backup_root == root or root in backup_root.parents:
        parser.error("--backup-dir must be outside --root")

    only_dir = None
    if args.only_dir:
        candidate = Path(args.only_dir)
        if not candidate.is_absolute():
            candidate = root / candidate
        only_dir = candidate.resolve()
        try:
            only_dir.relative_to(root)
        except ValueError:
            raise SystemExit("ERROR: --only-dir must be inside --root")
        if not only_dir.is_dir():
            raise SystemExit(f"ERROR: --only-dir is not a directory: {only_dir}")
        if not (only_dir / "headdata").is_file():
            raise SystemExit(f"ERROR: no headdata file in --only-dir: {only_dir}")

    if args.apply:
        print("WARNING: APPLY MODE. Files under this root will be modified.")
        print("Ensure this is a complete, quiescent COPY, not the live cache.")

    counts = {
        "v17_dirs": 0,
        "v18_dirs": 0,
        "other_versions": 0,
        "v17_racedata_files": 0,
        "v17_record_count": 0,
        "v18_racedata_files": 0,
        "v18_record_count": 0,
        "v17_empty": 0,
        "v18_empty": 0,
        "v17_missing": 0,
        "v18_missing": 0,
        "v17_to_convert": 0,
        "v18_to_convert": 0,
        "v17_converted": 0,
        "v18_converted": 0,
        "skipped_missing": 0,
        "headers_updated": 0,
        "errors": 0,
    }
    v17_files = {V17_RECORD_SIZE_64: 0, V17_RECORD_SIZE_32: 0, V18_RECORD_SIZE_64: 0}
    v17_records = {V17_RECORD_SIZE_64: 0, V17_RECORD_SIZE_32: 0, V18_RECORD_SIZE_64: 0}
    v18_files = {V18_RECORD_SIZE_64: 0, V18_RECORD_SIZE_32: 0}
    v18_records = {V18_RECORD_SIZE_64: 0, V18_RECORD_SIZE_32: 0}
    errors = []
    notes = []
    empty_dirs = {OLD_VERSION: [], NEW_VERSION: []}
    missing_dirs = {OLD_VERSION: [], NEW_VERSION: []}
    limit_reached = False
    diagnosed = set()

    walk_root = only_dir if only_dir is not None else root

    if args.progress:
        print("Discovering directories containing headdata...", file=sys.stderr, flush=True)

    directories = list(find_candidate_directories(walk_root, only_dir))
    if not directories:
        raise SystemExit(
            f"ERROR: no directories containing headdata found under {root}.\n"
            f"Hint: point --root at the pzs-ng storage directory "
            f"(zsconfig 'storage', e.g. {DEFAULT_ROOT})."
        )
    progress = Progress(len(directories), enabled=args.progress)

    for index, directory in enumerate(directories, start=1):
        head = directory / "headdata"
        race = directory / "racedata"

        try:
            if head.is_symlink() or not head.is_file():
                raise Problem("headdata", "headdata is not a regular, non-symlink file")
            header, version = read_header(head)

            if version == NEW_VERSION:
                counts["v18_dirs"] += 1
                kind, nrecords, layout = inspect_racedata(
                    race, (V18_RECORD_SIZE_64, V18_RECORD_SIZE_32), NEW_VERSION
                )
                if kind == "records":
                    counts["v18_racedata_files"] += 1
                    counts["v18_record_count"] += nrecords
                    v18_files[layout] += 1
                    v18_records[layout] += nrecords
                    if layout == V18_RECORD_SIZE_32:
                        counts["v18_to_convert"] += 1
                elif kind == "empty":
                    counts["v18_empty"] += 1
                    empty_dirs[NEW_VERSION].append(str(directory))
                else:
                    counts["v18_missing"] += 1
                    missing_dirs[NEW_VERSION].append(str(directory))

                if args.diagnose_layout:
                    key = (NEW_VERSION, layout) if layout is not None else None
                    if kind == "records" and (only_dir is not None or key not in diagnosed):
                        diagnosed.add(key)
                        sample = read_first_record(race, layout)
                        print(f"\n{race}  (v{NEW_VERSION}, {layout}-byte, {nrecords} records)")
                        print("\n".join(describe_record(sample, NEW_VERSION, layout)))
                    continue

                if args.apply and kind == "records" and layout == V18_RECORD_SIZE_32:
                    old_data = race.read_bytes()
                    if len(old_data) != nrecords * layout:
                        raise Problem("changed", "racedata changed while being read")
                    new_data = convert_records(old_data, layout, NEW_VERSION)
                    st = race.stat()
                    v18_backup = backup_location(
                        backup_root, root, directory, race.name, ".pzs-v18-32-original"
                    )
                    if not args.no_backup and not os.path.lexists(v18_backup):
                        backup_once(race, v18_backup)
                    atomic_write(
                        race, new_data, st.st_mode & 0o7777, st.st_uid, st.st_gid
                    )
                    counts["v18_converted"] += 1
                continue

            if version != OLD_VERSION:
                counts["other_versions"] += 1
                raise Problem("version", f"unexpected headdata version {version}")

            if args.limit and counts["v17_dirs"] >= args.limit:
                limit_reached = True
                break

            counts["v17_dirs"] += 1

            if args.diagnose_layout:
                kind, nrecords, layout = inspect_racedata(race, v17_record_sizes(args), OLD_VERSION)
                if kind == "records" and (only_dir is not None or (OLD_VERSION, layout) not in diagnosed):
                    diagnosed.add((OLD_VERSION, layout))
                    sample = read_first_record(race, layout)
                    print(f"\n{race}  (v{OLD_VERSION}, {layout}-byte, {nrecords} records)")
                    print("\n".join(describe_record(sample, OLD_VERSION, layout)))
                continue

            race_backup = backup_location(
                backup_root, root, directory, race.name, ".pzs-v17-original"
            )
            source = race

            # Only trust a retained original when it is actually needed: the
            # live racedata is gone, or it already holds v18-sized records
            # from an interrupted apply. Never let a stale backup overwrite
            # a live v17 file.
            if os.path.lexists(race_backup):
                if not os.path.lexists(race):
                    source = race_backup
                else:
                    # Detect an interrupted apply precisely: if the live file
                    # is exactly the backup converted to 400-byte records, the
                    # backup is the original we must use.  This also avoids
                    # size ambiguity when a converted file's length is also a
                    # multiple of a v17 record size.
                    try:
                        live_size = race.stat().st_size
                        backup_layouts = (
                            v17_record_sizes(args)
                            if args.v17_layout != "auto"
                            else (V17_RECORD_SIZE_64, V17_RECORD_SIZE_32)
                        )
                        bkind, bnrecords, blayout = inspect_racedata(
                            race_backup, backup_layouts, OLD_VERSION
                        )
                        if bkind == "records" and live_size == bnrecords * NEW_RECORD_SIZE:
                            converted_backup = convert_records(
                                race_backup.read_bytes(), blayout, OLD_VERSION
                            )
                            if race.read_bytes() == converted_backup:
                                source = race_backup
                    except (OSError, Problem):
                        pass

            kind, nrecords, layout = inspect_racedata(source, v17_record_sizes(args), OLD_VERSION)

            if kind == "records":
                counts["v17_racedata_files"] += 1
                counts["v17_record_count"] += nrecords
                v17_files[layout] += 1
                v17_records[layout] += nrecords
                if layout != V18_RECORD_SIZE_64:
                    counts["v17_to_convert"] += 1
            elif kind == "empty":
                counts["v17_empty"] += 1
                empty_dirs[OLD_VERSION].append(str(directory))
            else:
                counts["v17_missing"] += 1
                missing_dirs[OLD_VERSION].append(str(directory))

            if not args.apply:
                continue

            if kind == "missing":
                # Do not bless an incomplete directory as v18; leave it for review.
                counts["skipped_missing"] += 1
                continue

            if kind == "records" and layout != V18_RECORD_SIZE_64:
                old_data = source.read_bytes()
                if len(old_data) != nrecords * layout:
                    raise Problem("changed", "racedata changed while being read")
                new_data = convert_records(old_data, layout, OLD_VERSION)

                st = source.stat()
                if not args.no_backup:
                    if source == race:
                        note = ensure_matching_backup(source, race_backup)
                        if note:
                            notes.append(note)
                    if not os.path.lexists(race_backup):
                        backup_once(race, race_backup)
                atomic_write(race, new_data, st.st_mode & 0o7777, st.st_uid, st.st_gid)
                counts["v17_converted"] += 1

            # Preserve all seven remaining HEADDATA fields verbatim.
            new_header = struct.pack("<I", NEW_VERSION) + header[4:]
            hst = head.stat()
            head_backup = backup_location(
                backup_root, root, directory, head.name, ".pzs-v17-original"
            )
            if not args.no_backup and not os.path.lexists(head_backup):
                backup_once(head, head_backup)
            atomic_write(head, new_header, hst.st_mode & 0o7777, hst.st_uid, hst.st_gid)
            counts["headers_updated"] += 1

        except Problem as exc:
            counts["errors"] += 1
            errors.append((exc.category, str(directory), str(exc)))
        except OSError as exc:
            counts["errors"] += 1
            errors.append(("io", str(directory), str(exc)))
        except Exception as exc:
            counts["errors"] += 1
            errors.append(("other", str(directory), str(exc)))
        finally:
            progress.update(index)

    progress.finish()

    if args.diagnose_layout:
        sys.stdout.flush()
        if limit_reached:
            print(f"\nStopped early: --limit {args.limit} reached.", file=sys.stderr)
        if not diagnosed:
            print("\nNo racedata records were found to diagnose.", file=sys.stderr)
        if errors:
            print("\nProblems encountered during diagnosis", file=sys.stderr)
            for category, path, message in errors:
                print(f"  [{category}] {path}: {message}", file=sys.stderr)
        print("\nDiagnosis complete; no files were modified.", file=sys.stderr)
        return 1 if errors else 0

    if limit_reached:
        print(f"\nStopped early: --limit {args.limit} reached "
              f"({counts['v17_dirs']} v17 directories processed).", file=sys.stderr)
        notes.append(
            f"--limit {args.limit} reached after {counts['v17_dirs']} v17 "
            f"directories; remaining directories were not processed."
        )

    if only_dir is not None:
        scope = f"Scope: one directory only: {only_dir}"
    else:
        scope = f"Scope: entire cache root: {root}"

    footer = ["", scope]
    if not args.apply:
        footer += [
            "",
            "DRY RUN ONLY: cache files were not modified.",
            "Review the report, then test --apply only on a disposable cache copy.",
        ]
    else:
        footer += ["", "Apply completed for directories reported as converted."]
        if args.no_backup:
            footer.append(
                "Backup creation was disabled (--no-backup); original files were not retained."
            )
            footer.append("WARNING: an interrupted conversion may be harder to recover.")
        else:
            footer.append(
                f"Original racedata/headdata files were retained under {backup_root}."
            )
        footer.append(
            "Do not start PZS-NG until the converted copy has been independently validated."
        )

    console_lines = []
    console_lines += summary_section(
        args, counts, v17_files, v17_records, v18_files, v18_records, len(directories)
    )
    console_lines += explanation_section(args)
    console_lines += path_section(
        "Directories with empty racedata", empty_dirs, args.list_empty
    )
    console_lines += path_section(
        "Directories with missing racedata", missing_dirs, args.list_missing
    )
    console_lines += error_section(errors, args.list_errors)
    console_lines += notes_section(notes, False)
    console_lines += footer

    print("\n".join(console_lines))

    if args.log_errors:
        log_lines = [
            "pzs-race.py report",
            "==================",
            f"Generated: {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Host: {platform.node()}",
            f"Root: {root}",
            f"Mode: {'apply' if args.apply else 'dry-run'}",
            f"Command: {' '.join(sys.argv)}",
        ]
        log_lines += summary_section(
            args, counts, v17_files, v17_records, v18_files, v18_records, len(directories)
        )
        log_lines += explanation_section(args)
        log_lines += path_section(
            "Directories with empty racedata", empty_dirs, True
        )
        log_lines += path_section(
            "Directories with missing racedata", missing_dirs, True
        )
        log_lines += error_section(errors, True)
        log_lines += notes_section(notes, True)
        log_lines += footer
        log_path = new_log_path()
        try:
            log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
            print(f"\nFull report written to: {log_path}")
        except OSError as exc:
            print(f"\nWARNING: could not write report log {log_path}: {exc}", file=sys.stderr)

    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
