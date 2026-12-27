#!/usr/bin/env python3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import parse_qs, urlparse

HOST = '127.0.0.1'
PORT = 8090
DIR = Path(__file__).resolve().parent

RANGES = {
    'today': 'day of month $now == day of month $date && month $now == month $date && year $now == year $date',
    '24h': '$sampleage <= 24:00',
    '7d': '$sampleage <= 168:00',
    '30d': '$sampleage <= 720:00',
    'all': None,
}

ACTIVE_WIN_RE = re.compile(r'^\s*\(\*\)\s+\[.*?\]\s+(\S+?):\s+(.*)$')


def parse_hms(s):
    h, m, sec = s.strip().split(':')
    return int(h) * 3600 + int(m) * 60 + int(sec)


def run_stats(args):
    res = subprocess.run(['arbtt-stats', *args], capture_output=True, text=True)
    return res.stdout if res.returncode == 0 else ''


def parse_category(text, category):
    items = []
    unmatched = 0
    total = 0
    prefix = f'{category}:'
    for row in csv.DictReader(io.StringIO(text)):
        tag = row['Tag']
        secs = parse_hms(row['Time'])
        if tag == '(total time)':
            total = secs
        elif tag == '(unmatched time)':
            unmatched = secs
        else:
            name = tag[len(prefix):] if tag.startswith(prefix) else tag
            items.append({'tag': tag, 'name': name, 'seconds': secs})
    for item in items:
        item['pct'] = round(item['seconds'] * 100 / total, 1) if total else 0.0
    return {'items': items, 'unmatched': unmatched, 'total': total}


def parse_daily(text):
    days = {}
    for row in csv.DictReader(io.StringIO(text)):
        tag = row['Tag']
        if tag in ('(total time)', '(unmatched time)'):
            continue
        day = row['Day']
        name = tag.split(':', 1)[1] if ':' in tag else tag
        days.setdefault(day, {})[name] = parse_hms(row['Time'])
    return [{'day': d, 'activities': acts, 'total': sum(acts.values())} for d, acts in sorted(days.items())]


def parse_intervals(text):
    rows = []
    for row in csv.DictReader(io.StringIO(text)):
        rows.append({
            'tag': row['Tag'],
            'from': row['From'],
            'until': row['Until'],
            'seconds': parse_hms(row['Duration']),
        })
    return rows


def parse_inactive(text):
    for row in csv.DictReader(io.StringIO(text)):
        if row['Tag'] == 'inactive':
            return parse_hms(row['Time'])
    return 0


def parse_uncategorized(text):
    counts = Counter()
    for line in text.splitlines():
        m = ACTIVE_WIN_RE.match(line)
        if m:
            counts[(m.group(1), m.group(2))] += 1
    return [{'program': p, 'title': t, 'samples': c} for (p, t), c in counts.most_common(15)]


def query_dashboard(range_key, only):
    base = ['--min-percentage', '0']
    flt = RANGES.get(range_key, RANGES['24h'])
    if flt:
        base += ['--filter', flt]
    if only:
        base += ['--only', only]

    queries = {
        'Activity': [*base, '--category', 'Activity', '--output-format', 'csv'],
        'Project': [*base, '--category', 'Project', '--output-format', 'csv'],
        'Program': [*base, '--category', 'Program', '--output-format', 'csv'],
        'Web': [*base, '--category', 'Web', '--output-format', 'csv'],
        'TimeOfDay': [*base, '--category', 'TimeOfDay', '--output-format', 'csv'],
        'daily': [*base, '--for-each', 'day', '--category', 'Activity', '--output-format', 'csv'],
        'intervals_activity': [*base, '--intervals', 'Activity:', '--output-format', 'csv'],
        'intervals_project': [*base, '--intervals', 'Project:', '--output-format', 'csv'],
        'inactive': [*base, '--also-inactive', '--output-only', 'inactive', '--output-format', 'csv'],
    }

    with ThreadPoolExecutor(max_workers=9) as pool:
        futs = {k: pool.submit(run_stats, cmd) for k, cmd in queries.items()}
        raw = {k: f.result() for k, f in futs.items()}

    categories = {k: parse_category(raw[k], k) for k in ('Activity', 'Project', 'Program', 'Web', 'TimeOfDay')}
    act_intervals = parse_intervals(raw['intervals_activity'])
    proj_intervals = parse_intervals(raw['intervals_project'])
    active_secs = categories['Activity']['total']
    inactive_secs = parse_inactive(raw['inactive'])
    deep_secs = sum(i['seconds'] for i in act_intervals if i['seconds'] >= 900)
    longest = max(act_intervals, key=lambda i: i['seconds'], default=None)
    switches = max(0, len(act_intervals) - 1)
    switches_per_hr = round(switches / (active_secs / 3600), 1) if active_secs >= 300 else 0.0

    # Only dump uncategorized samples when "Other" exists
    uncat = {'web': [], 'activity': []}
    has_web_other = any(i['tag'] == 'Web:Other' for i in categories['Web']['items'])
    has_act_other = any(i['tag'] == 'Activity:Other' for i in categories['Activity']['items'])
    if has_web_other:
        uncat['web'] = parse_uncategorized(run_stats([*base, '--only', 'Web:Other', '--dump-samples']))
    if has_act_other:
        uncat['activity'] = parse_uncategorized(run_stats([*base, '--only', 'Activity:Other', '--dump-samples']))

    return {
        'range': range_key,
        'only': only,
        'generated_at': datetime.now().strftime('%H:%M:%S'),
        'summary': {
            'active_seconds': active_secs,
            'inactive_seconds': inactive_secs,
            'deep_focus_seconds': deep_secs,
            'deep_focus_pct': round(deep_secs * 100 / active_secs, 1) if active_secs else 0.0,
            'longest_block': longest,
            'block_count': len(act_intervals),
            'switches_per_hour': switches_per_hr,
        },
        'categories': categories,
        'daily': parse_daily(raw['daily']),
        'intervals': {'Activity': act_intervals, 'Project': proj_intervals},
        'uncategorized': uncat,
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == '/':
            body = (DIR / 'index.html').read_bytes()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path == '/api/stats':
            qs = parse_qs(parsed.query)
            range_key = qs.get('range', ['24h'])[0]
            if range_key not in RANGES:
                range_key = '24h'
            only = qs.get('only', [None])[0]
            body = json.dumps(query_dashboard(range_key, only)).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def log_message(self, fmt, *args):
        pass


class ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


if __name__ == '__main__':
    ReusableHTTPServer((HOST, PORT), Handler).serve_forever()
