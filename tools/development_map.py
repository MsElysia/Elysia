"""Offline lookup for Elysia's existing development lanes. No repository writes."""
import argparse
from graphlib import TopologicalSorter
import json
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]


def lookup(data, lane, role, query=None, root=None):
    if data['version'] != 1:
        raise ValueError('unsupported development map')
    lanes = data['lanes']
    expected = {'manual': (212, 'integration/windows-canonical'), 'auto': (233, 'auto/staging')}
    if {k: (v['relay'], v['branch']) for k, v in lanes.items()} != expected:
        raise ValueError('check lane configuration against live relays')
    caps = data['capabilities']
    graph = {}
    for key, cap in caps.items():
        deps = cap['requires']
        if set(deps) - caps.keys() or set(cap.get('lane_tests', {})) - lanes.keys():
            raise ValueError(f'unknown dependency or lane in {key}')
        graph[key] = deps
    order = list(TopologicalSorter(graph).static_order())
    result = []
    for key in order:
        cap = caps[key]
        tests = cap['tests'] + cap.get('lane_tests', {}).get(lane, [])
        paths = cap['source'] + tests
        for path in paths:
            parts = PurePosixPath(path).parts
            if not parts or parts[0] not in ('project_guardian', 'tests') or '..' in parts or chr(92) in path:
                raise ValueError(f'invalid path in {key}')
            if root is not None and not (root / path).is_file():
                raise ValueError(f'missing on {lane}: {path}')
        if not cap['source'] or not cap['acceptance'] or (not tests and not cap.get('gap')):
            raise ValueError(f'incomplete capability: {key}')
        if query and query != key and query.lstrip('#') not in map(str, cap['issues'] + cap['prs']):
            continue
        overlaps = {
            other: sorted(set(cap['source']).intersection(row['source']))
            for other, row in caps.items()
            if other != key and set(cap['source']).intersection(row['source'])
        }
        item = dict(cap, capability=key, tests=tests, shared_files=overlaps)
        item.pop('lane_tests', None)
        if tests:
            item.pop('gap', None)
        result.append(item)
    if not result:
        raise ValueError('no mapping for this selector, consult the roadmap')
    return dict(lane=lane, role=data['roles'][role], relay=lanes[lane]['relay'],
                branch=lanes[lane]['branch'], guidance=data['scope'], matches=result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('lane', choices=('manual', 'auto'))
    parser.add_argument('role', choices=list('12345'))
    parser.add_argument('query', nargs='?', help='capability, issue number or PR number')
    parser.add_argument('--check-root', type=Path, help='validate all mapped paths in a lane checkout')
    args = parser.parse_args()
    try:
        data = json.loads((ROOT / 'docs/development_map.json').read_text(encoding='utf-8'))
        print(json.dumps(lookup(data, args.lane, args.role, args.query, args.check_root), indent=2))
    except (ValueError, KeyError, OSError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
