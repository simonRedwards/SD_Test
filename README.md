# SD Card Capacity Verifier

Detects fake SD cards that report a larger capacity than they actually have.

Writes uniquely identifiable chunks across the full card, then reads them back to verify data integrity. Designed for macOS.

## Usage

```bash
python3 verify_sd.py              # interactive volume picker
python3 verify_sd.py --skip-write # verify existing chunks only
```

**Warning:** This will delete all data in the test folder on the SD card.
