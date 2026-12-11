"""Remove Python/import startup dead time before the simulated launch prompt."""

import argparse
import json
from pathlib import Path


def trim_start(source: Path, destination: Path):
    lines = source.read_text(encoding='utf-8').splitlines()
    header = json.loads(lines[0])
    if header.get('version') != 2:
        raise ValueError('Expected an asciicast v2 recording')
    events = [json.loads(line) for line in lines[1:]]
    start = next((i for i, event in enumerate(events) if event[1] == 'o' and 'demo@workstation' in event[2]), None)
    if start is None:
        raise ValueError('The simulated launch prompt was not recorded')
    offset = events[start][0]
    trimmed = [[round(event[0] - offset + 0.1, 6), *event[1:]] for event in events[start:]]
    destination.write_text(
        '\n'.join(json.dumps(item, ensure_ascii=False) for item in [header, *trimmed]) + '\n',
        encoding='utf-8',
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    trim_start(args.source, args.destination)


if __name__ == '__main__':
    main()
