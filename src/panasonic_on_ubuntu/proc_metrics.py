"""Aggregate Linux CPU and memory counters shared by desktop readouts."""
from pathlib import Path


def cpu_counters(path=Path('/proc/stat')):
    with path.open() as stream:
        columns = stream.readline().split()
    if not columns or columns[0] != 'cpu' or len(columns) < 5:
        raise ValueError('Missing aggregate CPU counters')
    # Guest ticks are already included in user and nice.
    counters = [int(value) for value in columns[1:9]]
    if any(value < 0 for value in counters):
        raise ValueError('Invalid CPU counters')
    idle = sum(counters[3:5])
    return sum(counters), idle


def memory_usage(path=Path('/proc/meminfo')):
    values = {}
    with path.open() as stream:
        for line in stream:
            key, _, rest = line.partition(':')
            if key in ('MemTotal', 'MemAvailable'):
                amount, unit = rest.split()
                if unit != 'kB':
                    raise ValueError('Unexpected memory unit')
                values[key] = int(amount)
                if len(values) == 2:
                    break
    total, available = values['MemTotal'], values['MemAvailable']
    if total <= 0 or not 0 <= available <= total:
        raise ValueError('Invalid memory counters')
    return total, 100 * (1 - available / total)
