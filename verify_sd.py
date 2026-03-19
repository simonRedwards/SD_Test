#!/usr/bin/env python3
"""
SD Card Capacity Verifier

Detects fake SD cards that report a larger capacity than they actually have.
Writes uniquely identifiable chunks across the full card, then reads them
back to verify. All data is written directly to the SD card — no Mac disk
space is needed beyond the script itself.

Usage:
    python3 verify_sd.py              # interactive volume picker
    python3 verify_sd.py --skip-write # verify existing chunks only

The script auto-discovers external/removable volumes and presents them
for selection. Internal volumes (Macintosh HD, boot disk, etc.) are
excluded and cannot be selected.

WARNING: This will DELETE all data in the test folder on the SD card.
"""

import hashlib
import os
import plistlib
import shutil
import subprocess
import sys
import time

CHUNK_SIZE = 256 * 1024 * 1024  # 256 MB per file


def generate_chunk(index: int, size: int) -> bytes:
    """Generate deterministic data for a given chunk index.

    Uses a repeating pattern derived from the index so we can regenerate
    the expected content during verification without storing anything.
    """
    # 64-byte pattern repeated to fill the chunk
    seed = f"SDVERIFY_CHUNK_{index:06d}_".encode()
    pattern = hashlib.sha256(seed).digest() + hashlib.sha256(seed[::-1]).digest()
    repeats = (size // len(pattern)) + 1
    return (pattern * repeats)[:size]


def get_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def format_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def write_phase(test_dir: str, total_space: int) -> int:
    """Write numbered chunk files across the card. Returns number of chunks written."""
    num_chunks = total_space // CHUNK_SIZE
    if num_chunks == 0:
        print("Error: card too small for even one test chunk.")
        sys.exit(1)

    print(f"\n--- WRITE PHASE ---")
    print(f"Card usable space: {format_bytes(total_space)}")
    print(f"Chunk size:        {format_bytes(CHUNK_SIZE)}")
    print(f"Chunks to write:   {num_chunks}")
    print()

    written = 0
    for i in range(num_chunks):
        filepath = os.path.join(test_dir, f"chunk_{i:06d}.bin")
        try:
            data = generate_chunk(i, CHUNK_SIZE)
            t0 = time.time()
            with open(filepath, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            elapsed = time.time() - t0
            speed = CHUNK_SIZE / elapsed / 1024 / 1024 if elapsed > 0 else 0
            written += 1
            print(
                f"  [{written}/{num_chunks}] Wrote chunk_{i:06d}.bin "
                f"({format_bytes(CHUNK_SIZE)}) — {speed:.1f} MB/s"
            )
        except OSError as e:
            print(f"  [{written}/{num_chunks}] Write FAILED at chunk {i}: {e}")
            print(f"  Card may be full (real capacity reached?).")
            break

    print(f"\nWrite phase complete: {written}/{num_chunks} chunks written.")
    return written


def verify_phase(test_dir: str, num_chunks: int) -> list:
    """Read back each chunk and compare against expected data. Returns list of failures."""
    print(f"\n--- VERIFY PHASE ---")
    print(f"Verifying {num_chunks} chunks...\n")

    failures = []
    for i in range(num_chunks):
        filepath = os.path.join(test_dir, f"chunk_{i:06d}.bin")
        offset_on_card = i * CHUNK_SIZE

        if not os.path.exists(filepath):
            failures.append((i, offset_on_card, "file missing"))
            print(f"  [FAIL] chunk_{i:06d}.bin — FILE MISSING")
            continue

        actual_size = os.path.getsize(filepath)
        if actual_size != CHUNK_SIZE:
            failures.append((i, offset_on_card, f"wrong size: {format_bytes(actual_size)}"))
            print(
                f"  [FAIL] chunk_{i:06d}.bin — WRONG SIZE "
                f"(expected {format_bytes(CHUNK_SIZE)}, got {format_bytes(actual_size)})"
            )
            continue

        # Drop OS file cache before reading so we read from the card itself
        try:
            os.system(f'purge 2>/dev/null')
        except Exception:
            pass

        with open(filepath, "rb") as f:
            actual_data = f.read()

        expected_data = generate_chunk(i, CHUNK_SIZE)
        expected_hash = get_hash(expected_data)
        actual_hash = get_hash(actual_data)

        if actual_hash != expected_hash:
            # Find first differing byte for diagnostics
            first_diff = None
            for j in range(min(len(expected_data), len(actual_data))):
                if expected_data[j] != actual_data[j]:
                    first_diff = j
                    break
            failures.append(
                (i, offset_on_card, f"data mismatch at byte {first_diff}")
            )
            print(
                f"  [FAIL] chunk_{i:06d}.bin @ {format_bytes(offset_on_card)} — "
                f"DATA MISMATCH (first diff at byte {first_diff})"
            )
        else:
            print(
                f"  [ OK ] chunk_{i:06d}.bin @ {format_bytes(offset_on_card)}"
            )

    return failures


def discover_removable_volumes() -> list[dict]:
    """Use diskutil to find only removable/ejectable volumes safe to test.

    Returns a list of dicts with keys: name, mount_point, size, disk_id, bus.

    macOS marks the built-in SD card reader as Internal (the reader is
    soldered to the logic board), so we cannot simply filter on Internal=false.
    Instead we scan ALL disks and identify safe candidates using:
      - Ejectable: true          (can be safely removed)
      - RemovableMedia: true     (media is not permanently attached)
      - OSInternalMedia: false   (not the boot/OS disk)
      - Not virtual/synthesized  (not an APFS container)
      - Not mounted at / or /System/Volumes/*
    """
    result = subprocess.run(
        ["diskutil", "list", "-plist"],
        capture_output=True,
    )
    if result.returncode != 0:
        print("Error: could not run diskutil.")
        sys.exit(1)

    plist = plistlib.loads(result.stdout)
    disk_ids = plist.get("AllDisksAndPartitions", [])

    volumes = []
    for disk in disk_ids:
        whole_disk = disk.get("DeviceIdentifier", "")
        info_result = subprocess.run(
            ["diskutil", "info", "-plist", whole_disk],
            capture_output=True,
        )
        if info_result.returncode != 0:
            continue
        info = plistlib.loads(info_result.stdout)

        # Skip virtual/synthesized disks (APFS containers, disk images, etc.)
        if info.get("VirtualOrPhysical", "").lower() == "virtual":
            continue

        # Must be ejectable removable media, not the OS disk
        if not info.get("Ejectable", False):
            continue
        if not info.get("RemovableMedia", False):
            continue
        if info.get("OSInternalMedia", True):
            continue

        bus = info.get("BusProtocol", "Unknown")

        # Collect mounted partitions from this disk
        partitions = disk.get("Partitions", [])
        # Some disks expose volumes at the top level (e.g. whole-disk FAT)
        if disk.get("MountPoint"):
            partitions = [disk] + partitions

        for part in partitions:
            mp = part.get("MountPoint", "")
            if not mp:
                continue
            name = part.get("VolumeName", "") or os.path.basename(mp)
            size = part.get("Size", 0)

            # Final safety net: never touch root or system volumes
            if mp == "/" or mp.startswith("/System/Volumes"):
                continue

            volumes.append({
                "name": name,
                "mount_point": mp,
                "size": size,
                "disk_id": part.get("DeviceIdentifier", whole_disk),
                "bus": bus,
            })

    return volumes


def select_volume(skip_write: bool) -> tuple[str, bool]:
    """Interactive volume picker. Returns (mount_point, skip_write)."""
    print("=" * 60)
    print("  SD CARD CAPACITY VERIFIER")
    print("=" * 60)
    print("\nScanning for external volumes...\n")

    volumes = discover_removable_volumes()

    if not volumes:
        print("No external/removable volumes found.")
        print("\nMake sure your SD card is inserted and mounted.")
        print("You can check with: diskutil list")
        sys.exit(1)

    print("External volumes detected:\n")
    for i, vol in enumerate(volumes, 1):
        print(
            f"  [{i}] {vol['name']}"
            f"  —  {format_bytes(vol['size'])}"
            f"  —  {vol['mount_point']}"
            f"  ({vol['bus']}, {vol['disk_id']})"
        )
    print(f"\n  [0] Cancel / exit\n")

    while True:
        choice = input("Select a volume number: ").strip()
        if choice == "0":
            print("Aborted.")
            sys.exit(0)
        try:
            idx = int(choice)
            if 1 <= idx <= len(volumes):
                break
        except ValueError:
            pass
        print(f"Please enter a number between 0 and {len(volumes)}.")

    selected = volumes[idx - 1]
    mount = selected["mount_point"]

    # Double-check it's still a mount point
    if not os.path.ismount(mount):
        print(f"\nError: '{mount}' is no longer mounted. Was the card removed?")
        sys.exit(1)

    stat = shutil.disk_usage(mount)
    print(f"\nSelected:       {selected['name']} ({mount})")
    print(f"Bus:            {selected['bus']}")
    print(f"Disk ID:        {selected['disk_id']}")
    print(f"Reported total: {format_bytes(stat.total)}")
    print(f"Currently free: {format_bytes(stat.free)}")

    return mount, skip_write


def main():
    skip_write = "--skip-write" in sys.argv

    mount, skip_write = select_volume(skip_write)
    test_dir = os.path.join(mount, "sd_verify_test")
    stat = shutil.disk_usage(mount)

    if not skip_write:
        print(f"\nThis will create a folder '{test_dir}'")
        print("and fill the card with test data.")
        print("ALL EXISTING DATA in that folder will be deleted.\n")

        confirm = input("Type YES to proceed: ")
        if confirm.strip() != "YES":
            print("Aborted.")
            sys.exit(0)

        # Clean up any previous run
        if os.path.exists(test_dir):
            shutil.rmtree(test_dir)
        os.makedirs(test_dir)

        num_written = write_phase(test_dir, stat.free)
    else:
        # Count existing chunks
        if not os.path.isdir(test_dir):
            print(f"Error: no test directory found at {test_dir}")
            sys.exit(1)
        chunks = sorted(f for f in os.listdir(test_dir) if f.startswith("chunk_"))
        num_written = len(chunks)
        print(f"Found {num_written} existing chunks to verify.")

    if num_written == 0:
        print("No chunks to verify.")
        sys.exit(1)

    failures = verify_phase(test_dir, num_written)

    # --- Report ---
    print("\n" + "=" * 60)
    total_tested = num_written * CHUNK_SIZE
    if failures:
        first_fail_offset = failures[0][1]
        print(f"  RESULT: SUSPICIOUS — {len(failures)} chunk(s) FAILED verification!")
        print(f"\n  Chunks tested:         {num_written}")
        print(f"  Data verified OK up to: ~{format_bytes(first_fail_offset)}")
        print(f"  First failure at:       ~{format_bytes(first_fail_offset)}")
        print(f"\n  The card's REAL capacity is likely around {format_bytes(first_fail_offset)}.")
        print(f"  This card may be FAKE.")
    else:
        print(f"  RESULT: ALL {num_written} CHUNKS VERIFIED OK")
        print(f"\n  Total data verified: {format_bytes(total_tested)}")
        print(f"  The card appears to be genuine at this capacity.")
    print("=" * 60)

    # Offer cleanup
    print(f"\nTest data is still on the card at: {test_dir}")
    cleanup = input("Delete test data? (y/n): ")
    if cleanup.strip().lower() == "y":
        shutil.rmtree(test_dir)
        print("Cleaned up.")
    else:
        print("Test data left on card. Delete it manually when done.")


if __name__ == "__main__":
    main()
