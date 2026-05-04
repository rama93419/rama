#!/usr/bin/env python3
"""
Backup script for context compression logic.
Creates a timestamped backup of all files involved in compression.

Run from the hermes-agent directory:
    python scripts/backup_compression.py

Backup goes to: ~/.hermes/backups/compression_backup_<timestamp>/
"""

import datetime
import hashlib
import os
import shutil
import sys
from pathlib import Path

HERMES_AGENT = Path("~/.hermes/hermes-agent").expanduser()
BACKUP_ROOT = Path("~/.hermes/backups").expanduser()

FILES_TO_BACKUP = {
    # Core compression logic
    "agent/context_compressor.py": "Core compressor: boundary finding, summarization, tool pair sanitization",
    "agent/context_engine.py": "Base class for context engines",
    # Compression trigger + session management
    "run_agent.py": "Main agent loop: compression triggers, session rotation, _compress_context",
    # Error classification
    "agent/error_classifier.py": "Error classification for 413/context-overflow → compress decisions",
    # Tests
    "tests/run_agent/test_compression_boundary.py": "Boundary alignment tests (orphan tool pairs)",
    "tests/run_agent/test_413_compression.py": "413/context-overflow → compress retry logic",
    "tests/run_agent/test_compression_persistence.py": "Compression session persistence",
    "tests/run_agent/test_413_compression.py": "413 compression tests",
}

TEST_FILES_EXTRA = [
    "tests/agent/test_context_compressor.py",
    "tests/run_agent/test_compression_feasibility.py",
    "tests/run_agent/test_compressor_fallback_update.py",
]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def backup_file(src: Path, dst_dir: Path, note: str = "") -> dict:
    """Copy one file, return info dict."""
    dst = dst_dir / src.name
    shutil.copy2(src, dst)
    return {
        "file": str(src.relative_to(HERMES_AGENT)),
        "backup": str(dst),
        "sha256": sha256(dst),
        "size": dst.stat().st_size,
        "note": note,
    }


def main():
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = BACKUP_ROOT / f"compression_backup_{ts}"
    backup_dir.mkdir(parents=True, exist_ok=True)

    results = []
    errors = []

    # Core files
    for rel_path, note in FILES_TO_BACKUP.items():
        src = HERMES_AGENT / rel_path
        if src.exists():
            results.append(backup_file(src, backup_dir, note))
        else:
            errors.append(f"  [MISSING] {rel_path}")

    # Extra test files (non-fatal)
    for rel_path in TEST_FILES_EXTRA:
        src = HERMES_AGENT / rel_path
        if src.exists():
            backup_file(src, backup_dir, "(test file)")

    # Write MANIFEST
    manifest = backup_dir / "MANIFEST.txt"
    with open(manifest, "w") as f:
        f.write(f"Context Compression Backup — {ts}\n")
        f.write(f"hermes-agent: {HERMES_AGENT}\n")
        f.write(f"Backup dir:   {backup_dir}\n")
        f.write(f"\n{'='*60}\n\n")
        for r in results:
            f.write(f"  {r['file']}\n")
            f.write(f"    backup: {r['backup']}\n")
            f.write(f"    sha256: {r['sha256']}  ({r['size']:,} bytes)\n")
            if r["note"]:
                f.write(f"    note:   {r['note']}\n")
            f.write("\n")
        if errors:
            f.write(f"\nMISSING FILES:\n")
            for e in errors:
                f.write(f"  {e}\n")

    # Write restore script
    restore_script = backup_dir / "restore.sh"
    with open(restore_script, "w") as f:
        f.write(f"""#!/bin/bash
# Restore script for compression backup: {ts}
# Run from the hermes-agent directory:
#   bash ~/.hermes/backups/compression_backup_{ts}/restore.sh

set -e

BACKUP_DIR="${{BASH_SOURCE%/*}}"
AGENT_DIR="${{AGENT_DIR:-$HOME/.hermes/hermes-agent}}"

echo "Restoring compression files from:"
echo "  $BACKUP_DIR"
echo "  → $AGENT_DIR"
echo ""

""")
        for r in results:
            dst_rel = r["backup"].replace(str(backup_dir) + "/", "")
            f.write(f"cp \"$BACKUP_DIR/{dst_rel}\" \"$AGENT_DIR/{r['file']}\"\n")
            f.write(f'echo "  Restored: {r["file"]}"\n')

        f.write("""
echo ""
echo "Done. To verify:"
echo "  python -c 'import ast; ast.parse(open(\"$AGENT_DIR/agent/context_compressor.py\").read())'"
echo "  python -c 'import ast; ast.parse(open(\"$AGENT_DIR/run_agent.py\").read())'"
""")
    os.chmod(restore_script, 0o755)

    # Print summary
    print(f"\nBackup complete: {backup_dir}\n")
    print(f"Backed up {len(results)} files, {len(errors)} missing")
    for r in results:
        print(f"  ✓ {r['file']}")
    for e in errors:
        print(f"  ✗ {e}")

    print(f"\nRestore with:")
    print(f"  bash {restore_script}")
    print(f"\nManifest: {manifest}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
