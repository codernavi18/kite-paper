#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p target/release
python3 - <<'PY'
from pathlib import Path
from zipapp import create_archive

create_archive(
    Path("src"),
    target=Path("target/release/kite-paper"),
    interpreter="/usr/bin/env python3",
    filter=lambda path: "__pycache__" not in path.parts and path.suffix != ".pyc",
)
PY
chmod 755 target/release/kite-paper
echo "Built target/release/kite-paper"
