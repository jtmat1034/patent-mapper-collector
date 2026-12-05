#!/bin/sh
# Build the package for Max: handoff scripts + the dataset README + the scorer.
set -e
cd "$(dirname "$0")/.."
rm -rf /tmp/patent-mapper-v10 && mkdir -p /tmp/patent-mapper-v10
cp handoff/download.py handoff/load_example.py evaluate.py /tmp/patent-mapper-v10/
cp DATASET_README.md /tmp/patent-mapper-v10/README.md
cd /tmp && rm -f patent-mapper-v10.zip && zip -qr patent-mapper-v10.zip patent-mapper-v10 && echo /tmp/patent-mapper-v10.zip
