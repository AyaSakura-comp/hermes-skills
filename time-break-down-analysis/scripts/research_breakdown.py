#!/usr/bin/env python3
"""Research time breakdown on the live stack: pi (as installed) + the nodriver browser extension + Strata.

Each question runs through `pi -p` in an isolated agent dir (a copy of ~/.pi/agent's settings, same
extensions and models) whose browser worker carries timing probes (research_probe_worker.py, on its own
socket, Chrome profile and Xvfb: the production worker and its logged-in profile are never touched).
Strata's engine and trie logs are stamped while it runs. The three timelines are merged per question
into one Gantt chart, plus a side-by-side comparison and a summary table.

  python3 research_breakdown.py --preset                 # 5 standard search cases
  python3 research_breakdown.py -q "問題一" -q "問題二"  # your own questions
  options: --thinking low|off|medium|high (default low), --retries N (default 1: a run that another
           client cut into on Strata is run again), --no-warmup, --model provider/id, --out DIR,
           --ext DIR (a staged extension: ./install.sh --stage DIR, measured before it is installed)

Takes about 40 s per question plus a 30 s warm-up. Prints the files at the end:
DIR/summary.md, DIR/gantt-compare.png, DIR/gantt-<case>.png, DIR/metrics.json.
"""
import argparse, json, os, re, shutil, subprocess, sys, threading, time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from plot_gantt import plot_lane_gantt, plot_multiversion_comparison  # noqa: E402

HOME = Path.home()
AGENT = HOME / '.pi' / 'agent'
EXT = AGENT / 'extensions' / 'nodriver-browser'
PI = HOME / '.local' / 'bin' / 'pi'
STRATA_LOG = HOME / 'src' / 'Strata' / 'strata-iq3_s.log'
TRIE_LOG = HOME / '.cache' / 'llama-slots' / 'trie-kv.jsonl'
PROFILE = HOME / '.cache' / 'research-tb' / 'profile'  # a test profile, never the logged-in one

PRESET = [
    ('c1-活動', '這個週末台北有什麼展覽或活動？'),
    ('c2-數據', '2026 年勞保的月投保薪資上限是多少？'),
    ('c3-交通', '台鐵自強號從台北到花蓮要多久？票價多少？'),
    ('c4-產品比較', 'iPhone 17 Pro 和 Pixel 10 Pro 的相機規格差在哪裡？'),
    ('c5-英文', 'What is the latest stable version of Python and what are its main new features?'),
]
WARMUP = '今天台北天氣如何？'
LINE = re.compile(r'prompt (\d+) tokens = (\d+) reused \+ (\d+)(?: of \d+)? read in (\d+) ms .*?, (\d+) generated in (\d+) ms')
LEGEND = {'open': '搜尋', 'submit': 'crawl（第一頁開始→最後一頁結束）', 'ground': 'evidence 送到 pi',
          'fill': 'Strata 讀 prompt（預填）', 'plan': '模型生成', 'settle': 'pi 等待 / TTFT',
          'io': '其他 client / 交付', 'default': 'pi 工具視窗 / 多餘一輪'}


def log(msg):
    print(f'[{time.strftime("%H:%M:%S")}] {msg}', flush=True)


# --- the rig -------------------------------------------------------------------------------------

def mirror_agent(dest: Path, ext: Path | None = None):
    """An agent dir that shares ~/.pi/agent's extensions, models and skills but has its own settings copy,
    sessions and browser files, so test runs never write into the real one. `ext`: a staged nodriver-browser
    (install.sh --stage DIR) used instead of the installed one; it borrows the installed venv."""
    dest.mkdir(parents=True)
    if ext:
        (dest / 'extensions').mkdir()
        for entry in (AGENT / 'extensions').iterdir():
            (dest / 'extensions' / entry.name).symlink_to(ext if entry.name == EXT.name else entry)
        if not (ext / '.venv').exists():
            (ext / '.venv').symlink_to(EXT / '.venv')
    skip = re.compile(r'^(sessions|settings\.json|nodriver-.*|.*\.sock(\.lock)?|.*\.bak.*|extension-backups|'
                      r'extensions-backup-.*|research-artifacts)$')
    for entry in AGENT.iterdir():
        if not skip.match(entry.name) and not (dest / entry.name).exists():
            (dest / entry.name).symlink_to(entry)
    shutil.copy2(AGENT / 'settings.json', dest / 'settings.json')


class Watcher(threading.Thread):
    """Strata's engine log and trie log, each new line stamped with its arrival time."""

    def __init__(self):
        super().__init__(daemon=True)
        self.lines, self.stop = [], threading.Event()
        self.files = {}
        for name, path in (('engine', STRATA_LOG), ('trie', TRIE_LOG)):
            if path.exists():
                f = open(path, errors='replace')
                f.seek(0, os.SEEK_END)
                self.files[name] = [f, '']

    def run(self):
        while not self.stop.is_set():
            for name, state in self.files.items():
                chunk = state[0].read()
                if chunk:
                    state[1] += chunk
                    *done, state[1] = state[1].split('\n')
                    now = time.time()
                    self.lines += [(now, name, line) for line in done if line.strip()]
            time.sleep(0.05)


def start_worker(out: Path, sock: Path, trace: Path, unit: str, ext: Path = EXT):
    PROFILE.mkdir(parents=True, exist_ok=True)
    cmd = ['systemd-run', '--user', f'--unit={unit}', '--collect', '-p', f'WorkingDirectory={out}',
           f'--setenv=PI_AGENT_DIR={out / "agent"}', f'--setenv=PI_NODRIVER_PROFILE={PROFILE}',
           f'--setenv=HOME={HOME}', f'--setenv=PATH={os.environ.get("PATH", "")}',
           'xvfb-run', '-a', '-s', '-screen 0 1440x900x24',
           str(ext / '.venv' / 'bin' / 'python'), str(HERE / 'research_probe_worker.py'), str(ext), str(trace), str(sock)]
    subprocess.run(cmd, check=True, capture_output=True)
    for _ in range(300):
        if sock.exists():
            return
        time.sleep(0.1)
    raise RuntimeError(f'probe worker did not open {sock}; see journalctl --user -u {unit}')


def run_pi(out: Path, sock: Path, prompt: str, thinking: str, model: str | None, timeout: int):
    env = {**os.environ, 'PI_CODING_AGENT_DIR': str(out / 'agent'), 'PI_AGENT_DIR': str(out / 'agent'),
           'PI_NODRIVER_SOCKET': str(sock), 'PI_NODRIVER_PROFILE': str(PROFILE)}
    cmd = [str(PI), '-p', '--mode', 'json', '--thinking', thinking, '--no-session']
    if model:
        cmd += ['--model', model]
    events = []
    proc = subprocess.Popen(cmd + [prompt], cwd=HOME, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, bufsize=1)
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    try:
        for line in proc.stdout:
            try:
                events.append({'t': time.time(), **json.loads(line)})
            except ValueError:
                pass
        proc.wait()
    finally:
        timer.cancel()
    return events


# --- one run: spans and metrics ------------------------------------------------------------------

def analyse(events, trace, watch):
    if not events:
        return {'error': 'pi 沒有輸出任何事件（逾時或啟動失敗）'}
    t0, t_end = events[0]['t'], events[-1]['t']
    rel = lambda t: round(t - t0, 3)

    msgs, cur, tool, det = [], None, {}, {}
    for e in events:
        ty = e.get('type')
        if ty == 'message_start' and e['message'].get('role') == 'assistant':
            cur = {'start': e['t'], 'first': None, 'text_first': None}
        elif ty == 'message_update' and cur:
            kind = e['assistantMessageEvent'].get('type')
            if cur['first'] is None and kind in ('thinking_delta', 'text_delta', 'toolcall_delta'):
                cur['first'] = e['t']
            if cur['text_first'] is None and kind == 'text_delta':
                cur['text_first'] = e['t']
        elif ty == 'message_end' and e['message'].get('role') == 'assistant' and cur:
            content = e['message'].get('content') or []
            cur.update(end=e['t'], tool=any(p.get('type') == 'toolCall' for p in content),
                       text=any(p.get('type') == 'text' and p.get('text', '').strip() for p in content))
            cur['first'] = cur['first'] or cur['end']
            msgs.append(cur)
            cur = None
        elif ty == 'tool_execution_start' and e.get('toolName') == 'research' and 'start' not in tool:
            tool['start'] = e['t']
        elif ty == 'tool_execution_end' and e.get('toolName') == 'research' and 'end' not in tool:
            tool['end'] = e['t']
            tool['prefill'] = ((e.get('result') or {}).get('details') or {}).get('prefill')
            tool['phase'] = ((e.get('result') or {}).get('details') or {}).get('phase')
        elif ty == 'tool_execution_start' and e.get('toolName') == 'research_details' and 'start' not in det:
            det['start'] = e['t']
        elif ty == 'tool_execution_end' and e.get('toolName') == 'research_details' and 'end' not in det:
            det['end'] = e['t']
            det['prefill'] = ((e.get('result') or {}).get('details') or {}).get('prefill')
    if 'end' not in tool:
        return {'error': '模型沒有呼叫 research'}
    texts = [m for m in msgs if m['text']]
    if not texts:
        return {'error': '模型沒有給出文字回答'}
    call = [m for m in msgs if m['tool'] and m['end'] <= tool['start'] + 0.05][-1]
    next_turn = [m for m in msgs if m['start'] >= tool['end']][0]
    answer = texts[-1]
    # Early answer: research gave snippets, the next message is the preliminary answer (text + research_details),
    # and the complete answer follows research_details. `after` is the message the evidence wait ends in.
    early = 'end' in det and det['start'] >= tool['end']
    prelim = next_turn if early else None
    after = [m for m in msgs if m['start'] >= det['end']][0] if early and any(m['start'] >= det['end'] for m in msgs) else next_turn
    if early and after is prelim:
        return {'error': 'research_details 之後沒有回答'}
    gate = det['end'] if early else tool['end']

    trace = [j for j in trace if t0 - 1 <= j['t'] <= t_end + 1]
    starts = {j['key']: j for j in trace if j['ev'].endswith('_start') and 'key' in j}
    searches = [(starts[j['key']]['attempt'], starts[j['key']]['engine'], starts[j['key']]['t'], j['t'])
                for j in trace if j['ev'] == 'search_end' and j['key'] in starts]
    crawls = [(starts[j['key']]['t'], j['t']) for j in trace if j['ev'] == 'crawl_end' and j['key'] in starts]
    page_events = [j for j in trace if j['ev'] == 'page']
    fetched = [j for j in page_events if j.get('ok') and j.get('chars', 0) > 200]   # real page text came back
    used = [j for j in page_events if j.get('passages_after', 0) > j.get('passages_before', 0)]   # a passage went into the evidence
    frames = [(j['t'], j['chars']) for j in trace if j['ev'] == 'frame' and j.get('type') == 'progress']
    deliver = next((j['t'] for j in trace if j['ev'] == 'deliver_start'), None)
    job_end = next((j['t'] for j in trace if j['ev'] == 'job_end'), None)
    job_start = next((j['t'] for j in trace if j['ev'] == 'job_start'), tool['start'])

    # Strata requests (one engine line each, stamped when it finished) and who sent them
    reqs = []
    for t, src, line in watch:
        m = src == 'engine' and LINE.search(line)
        if m and t0 - 30 <= t <= t_end + 1:
            total, reused, read, read_ms, gen, gen_ms = map(int, m.groups())
            start = t - (read_ms + gen_ms) / 1000
            if t > t0:
                reqs.append(dict(total=total, reused=reused, read=read, gen=gen, start=start,
                                 read_end=start + read_ms / 1000, end=t, kind='other'))
    for msg in msgs:  # a reply is the request ending with it, plus the passes before it that it continues
        cands = [r for r in reqs if r['gen'] > 1 and msg['start'] - 0.5 <= r['end'] <= msg['end'] + 1.5]
        if not cands:
            continue
        chain = [min(cands, key=lambda r: abs(r['end'] - msg['end']))]
        while True:
            prev = [r for r in cands if r is not chain[0] and r['end'] <= chain[0]['start'] + 0.5
                    and abs(r['total'] + r['gen'] - chain[0]['reused']) <= 4]
            if not prev:
                break
            chain.insert(0, prev[0])
        for r in chain:
            r['kind'], r['msg'] = 'chat', msg
        msg['reqs'] = chain
    base = call.get('reqs', [{}])[0].get('total', 0)
    for r in reqs:
        if r['kind'] == 'other' and r['gen'] <= 1 and r['total'] >= base - 200 \
                and tool['start'] - 0.5 <= r['start'] and r['end'] <= after['start'] + 0.5:
            r['kind'] = 'warm'
    window = (call['start'], answer['first'])
    # The same first-token definition as the one-step answer (thinking counts); the first answer text is reported too.
    first_seen = prelim['first'] if early else answer['first']
    others = [r for r in reqs if r['kind'] == 'other' and r['end'] > window[0] and r['start'] < window[1]]
    warms = [r for r in reqs if r['kind'] == 'warm']

    spans = []

    def span(lane, cat, a, b, phase=''):
        if b - a > 0.005:
            spans.append({'lane': lane, 'category': cat, 'phase': phase or lane, 'rel_start': rel(a),
                          'duration_sec': round(b - a, 3)})
    L = ['pi：模型寫 research 呼叫', 'pi：research 工具（pi 看到的）', 'pi：初步答案（只看摘要）',
         'pi：research_details（等爬完）', 'pi：等預填做完才送回答', 'pi：模型又呼叫工具（多一輪）', 'pi：回答（TTFT → 輸出）']
    span(L[0], 'plan', call['start'], call['end'])
    span(L[1], 'default', tool['start'], tool['end'])
    if early:
        span(L[2], 'settle', prelim['start'], first_seen, 'TTFT')
        span(L[2], 'plan', first_seen, prelim['end'], '輸出')
        span(L[3], 'default', det['start'], det['end'])
    span(L[4], 'settle', gate, after['start'])
    if after is not answer:
        span(L[5], 'default', after['start'], answer['start'])
    span(L[6], 'settle', answer['start'], answer['first'], 'TTFT')
    span(L[6], 'plan', answer['first'], answer['end'], '輸出')
    for attempt, engine, a, b in sorted(searches):
        span(f'搜尋 {attempt}（{engine}）', 'open', a, b)
        L.append(f'搜尋 {attempt}（{engine}）')
    crawl_lane = f'crawl（{len(crawls)} 頁並行）'
    if crawls:
        span(crawl_lane, 'submit', min(a for a, _ in crawls), max(b for _, b in crawls))
    for t, chars in frames:
        spans.append({'lane': 'evidence 送到 pi', 'category': 'ground', 'phase': str(chars), 'rel_start': rel(t),
                      'duration_sec': 0.06})
    if deliver and job_end:
        span('交付（等圖片 + 收尾）', 'io', deliver, job_end)
    lanes = {'warm': 'Strata：預填 warm（/completion）', 'chat': 'Strata：對話請求', 'other': 'Strata：其他 client 的請求'}
    for r in reqs:
        if r['kind'] == 'other':
            if r['end'] > window[0] - 2 and r['start'] < answer['end']:
                span(lanes['other'], 'io', r['start'], r['end'])
        else:
            span(lanes[r['kind']], 'fill', r['start'], r['read_end'], f"讀 {r['read']} tok")
            span(lanes[r['kind']], 'plan', r['read_end'], r['end'])
    L += [crawl_lane, 'evidence 送到 pi', '交付（等圖片 + 收尾）', *lanes.values()]
    spans.sort(key=lambda s: (L.index(s['lane']), s['rel_start']))

    final = answer.get('reqs') or []
    cw = (min(a for a, _ in crawls), max(b for _, b in crawls)) if crawls else (tool['start'], tool['end'])
    overlap = sum(max(0, min(r['read_end'], cw[1]) - max(r['start'], cw[0])) for r in warms)
    sw = (min(x[2] for x in searches), max(x[3] for x in searches)) if searches else (job_start, job_start)
    summary = [
        {'phase': '模型寫 research 呼叫', 'start': rel(call['start']), 'dur': round(call['end'] - call['start'], 2), 'cat': 'plan'},
        {'phase': f'搜尋（{len(searches)} 個查詢）', 'start': rel(sw[0]), 'dur': round(sw[1] - sw[0], 2), 'cat': 'open'},
        {'phase': f'crawl（{len(crawls)} 頁）', 'start': rel(cw[0]), 'dur': round(cw[1] - cw[0], 2), 'cat': 'submit'},
    ]
    if warms:
        summary.append({'phase': f'預填 warm ×{len(warms)}（{sum(r["read"] for r in warms)} tok）', 'start': rel(warms[0]['start']),
                        'dur': round(warms[-1]['end'] - warms[0]['start'], 2), 'cat': 'fill'})
    if early:
        summary += [
            {'phase': '摘要→初步答案第一個字', 'start': rel(prelim['start']), 'dur': round(first_seen - prelim['start'], 2), 'cat': 'settle'},
            {'phase': '初步答案輸出', 'start': rel(first_seen), 'dur': round(prelim['end'] - first_seen, 2), 'cat': 'plan'},
            {'phase': 'research_details 等爬完', 'start': rel(det['start']), 'dur': round(det['end'] - det['start'], 2), 'cat': 'default'},
        ]
    summary.append({'phase': '工具結束→送出回答（等預填）', 'start': rel(gate), 'dur': round(after['start'] - gate, 2), 'cat': 'settle'})
    if after is not answer:
        summary.append({'phase': '多一輪工具呼叫', 'start': rel(after['start']), 'dur': round(answer['start'] - after['start'], 2), 'cat': 'default'})
    summary += [
        {'phase': f'回答 TTFT（讀 {final[0]["read"] if final else "?"} tok）', 'start': rel(answer['start']), 'dur': round(answer['first'] - answer['start'], 2), 'cat': 'settle'},
        {'phase': '回答輸出', 'start': rel(answer['first']), 'dur': round(answer['end'] - answer['first'], 2), 'cat': 'plan'},
    ]
    return {
        'spans': spans, 'summary': summary,
        'call_s': round(call['end'] - call['start'], 2),
        'search_lead_s': round(tool['start'] - job_start, 2),
        'search_s': round(sw[1] - sw[0], 2), 'searches': len(searches),
        'crawl_s': round(cw[1] - cw[0], 2), 'pages': len(crawls), 'pages_fetched': len(fetched), 'pages_used': len(used),
        'fetched_chars': sum(j.get('chars', 0) for j in fetched),
        'tool_s': round(tool['end'] - tool['start'], 2),
        'evidence_chars': frames[-1][1] if frames else 0,
        'warms': [{'read': r['read'], 'reused': r['reused'], 'start': rel(r['start']), 'end': rel(r['end'])} for r in warms],
        'warm_crawl_overlap_s': round(overlap, 2),
        'pin_wait_s': round(after['start'] - gate, 2),
        'extra_turn_s': round(answer['start'] - after['start'], 2) if after is not answer else 0,
        'early': early,
        'prelim_first_token_s': rel(first_seen) if early else None,
        'prelim_end_s': rel(prelim['end']) if early else None,
        'prelim_text_s': rel(prelim['text_first']) if early and prelim['text_first'] else None,
        'details_s': round(det['end'] - det['start'], 2) if early else None,
        'details_prefill': det.get('prefill'),
        'answer_read_tokens': final[0]['read'] if final else None,
        'answer_ttft_s': round(answer['first'] - answer['start'], 2),
        'ttft_after_tool_s': round(answer['first'] - gate, 2),
        'first_token_s': rel(first_seen),
        'full_first_token_s': rel(answer['first']),
        'answer_decode_s': round(answer['end'] - answer['first'], 2),
        'total_s': rel(answer['end']),
        'other_client_requests': [{'tokens': r['total'], 'start': rel(r['start']), 'end': rel(r['end'])} for r in others],
        'pi_prefill': tool.get('prefill'),
        'server_log': bool(reqs),
    }


# --- report --------------------------------------------------------------------------------------

def report(out: Path, results, meta):
    rows = [
        ('模型寫 research 呼叫', lambda m: f"{m['call_s']:.1f}"),
        ('搜尋（比工具早開始）', lambda m: f"{m['search_s']:.1f}（早 {m['search_lead_s']:.1f}）"),
        ('crawl 時間', lambda m: f"{m['crawl_s']:.1f}"),
        ('頁數：嘗試 / 抓到 / 用進 evidence', lambda m: f"{m['pages']} / {m.get('pages_fetched', '?')} / {m.get('pages_used', '?')}"),
        ('evidence 字數', lambda m: str(m['evidence_chars'])),
        ('預填次數（共讀 token）', lambda m: f"{len(m['warms'])}（{sum(w['read'] for w in m['warms'])}）"),
        ('預填和 crawl 重疊', lambda m: f"{m['warm_crawl_overlap_s']:.1f}"),
        ('初步答案第一個正文字', lambda m: f"{m['prelim_text_s']:.1f}" if m.get('prelim_text_s') else '—'),
        ('初步答案寫完（送出起算）', lambda m: f"{m['prelim_end_s']:.1f}" if m.get('early') else '—'),
        ('research_details 等爬完', lambda m: f"{m['details_s']:.1f}" if m.get('early') else '—'),
        ('工具結束後等預填', lambda m: f"{m['pin_wait_s']:.1f}"),
        ('多一輪工具呼叫', lambda m: f"{m['extra_turn_s']:.1f}" if m['extra_turn_s'] else '—'),
        ('回答讀幾個 token', lambda m: str(m['answer_read_tokens'] or '?')),
        ('回答第一個字要等', lambda m: f"{m['answer_ttft_s']:.1f}"),
        ('工具結束到第一個字', lambda m: f"{m['ttft_after_tool_s']:.1f}"),
        ('**送出到第一個字（使用者看到）**', lambda m: f"**{m['first_token_s']:.1f}**" + ('（初步）' if m.get('early') else '')),
        ('**送出到完整答案第一個 token**', lambda m: f"**{m['full_first_token_s']:.1f}**"),
        ('回答輸出', lambda m: f"{m['answer_decode_s']:.1f}"),
        ('總時間', lambda m: f"{m['total_s']:.1f}"),
    ]
    ok = [(name, m) for name, m in results if 'error' not in m]
    lines = [f"# Research time breakdown（{meta['when']}）", '',
             f"模型 {meta['model']}，thinking {meta['thinking']}，單位：秒。", '']
    if ok:
        lines += ['| | ' + ' | '.join(name for name, _ in ok) + ' |', '|---|' + '---|' * len(ok)]
        lines += [f'| {label} | ' + ' | '.join(fmt(m) for _, m in ok) + ' |' for label, fmt in rows]
    notes = []
    for name, m in results:
        if 'error' in m:
            notes.append(f'- {name}：沒有量到（{m["error"]}）')
            continue
        if m['other_client_requests']:
            notes.append(f"- {name}：Strata 有其他 client 插隊 {len(m['other_client_requests'])} 次，數字不代表一般情況")
        if not m['server_log']:
            notes.append(f'- {name}：沒有 Strata 紀錄（模型不是 Strata），只有 pi 和瀏覽器的時間')
        if not m.get('early'):
            notes.append(f'- {name}：沒有走兩段式（research 直接給了完整 evidence）')
        if m['extra_turn_s']:
            notes.append(f"- {name}：模型拿到 evidence 後又呼叫了一次工具，多花 {m['extra_turn_s']:.1f} 秒")
    if notes:
        lines += ['', *notes]
    lines += ['', '圖：', f"- 比較：{out / 'gantt-compare.png'}"] + [f"- {name}：{out / f'gantt-{name}.png'}" for name, _ in ok]
    (out / 'summary.md').write_text('\n'.join(lines) + '\n')
    (out / 'metrics.json').write_text(json.dumps({name: {k: v for k, v in m.items() if k != 'spans'} for name, m in results},
                                                 ensure_ascii=False, indent=1))
    for name, m in ok:
        plot_lane_gantt(m['spans'], f"{name} research time breakdown ({m['total_s']:.1f}s)", str(out / f'gantt-{name}.png'), LEGEND)
    if ok:
        versions = [{'name': f"{name} — 第一個字 {m['first_token_s']:.1f}s，完整答案 {m['full_first_token_s']:.1f}s，總 {m['total_s']:.1f}s", 'spans': m['summary']}
                    for name, m in ok]
        plot_multiversion_comparison(versions, f"research time breakdown（{meta['model']}，thinking {meta['thinking']}）",
                                     str(out / 'gantt-compare.png'))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('-q', '--question', action='append', default=[], help='a question to research (repeatable)')
    ap.add_argument('--preset', action='store_true', help='the 5 standard search cases')
    ap.add_argument('--thinking', default='low')
    ap.add_argument('--model', help='provider/id; default: the default model in ~/.pi/agent/settings.json')
    ap.add_argument('--retries', type=int, default=1, help='runs again when another client cut in on Strata')
    ap.add_argument('--no-warmup', action='store_true')
    ap.add_argument('--timeout', type=int, default=300, help='seconds per pi run')
    ap.add_argument('--out', help='output dir (default ~/.cache/research-tb/<time>)')
    ap.add_argument('--ext', help='a staged nodriver-browser (install.sh --stage DIR) to measure instead of the installed one')
    a = ap.parse_args()
    cases = (PRESET if a.preset else []) + [(f'q{i + 1}', q) for i, q in enumerate(a.question)]
    if not cases:
        ap.error('give --preset or at least one -q')
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    out = Path(a.out).expanduser() if a.out else HOME / '.cache' / 'research-tb' / stamp
    out.mkdir(parents=True, exist_ok=True)
    sock, trace_path, unit = out / 'w.sock', out / 'trace.jsonl', f'research-tb-{stamp}'
    if len(str(sock)) > 100:
        sys.exit(f'output dir too long for a unix socket: {out}')
    settings = json.loads((AGENT / 'settings.json').read_text())
    meta = {'when': datetime.now().strftime('%Y-%m-%d %H:%M'), 'thinking': a.thinking,
            'model': a.model or f"{settings.get('defaultProvider')}/{settings.get('defaultModel')}"}
    ext = Path(a.ext).expanduser().resolve() if a.ext else None
    if ext:
        meta['ext'] = str(ext)
    mirror_agent(out / 'agent', ext)
    watcher = Watcher()
    watcher.start()
    log(f'probe worker {unit}, output {out}')
    start_worker(out, sock, trace_path, unit, ext or EXT)
    results = []
    try:
        if not a.no_warmup:
            log('warm-up run (starts Chrome; not reported)')
            run_pi(out, sock, WARMUP, a.thinking, a.model, a.timeout)
        for name, question in cases:
            for attempt in range(a.retries + 1):
                log(f'{name}: {question}' + (f' (again, try {attempt + 1})' if attempt else ''))
                events = run_pi(out, sock, question, a.thinking, a.model, a.timeout)
                (out / f'events-{name}-{attempt + 1}.jsonl').write_text(''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in events))
                time.sleep(0.3)
                trace = [json.loads(l) for l in trace_path.read_text().splitlines() if l.strip()]
                m = analyse(events, trace, list(watcher.lines))
                if 'error' in m:
                    log(f'  {m["error"]}')
                else:
                    log(f"  total {m['total_s']:.1f}s, tool {m['tool_s']:.1f}s, warms {len(m['warms'])}, "
                        f"tool end → first token {m['ttft_after_tool_s']:.1f}s"
                        + (f", {len(m['other_client_requests'])} other-client request(s)" if m['other_client_requests'] else ''))
                if 'error' in m or not m['other_client_requests']:
                    break  # only a run another client cut into is run again
            results.append((name, m))
    finally:
        subprocess.run(['systemctl', '--user', 'stop', unit], capture_output=True)
        watcher.stop.set()
    report(out, results, meta)
    print((out / 'summary.md').read_text())
    print('files:')
    for p in [out / 'summary.md', out / 'gantt-compare.png'] + [out / f'gantt-{n}.png' for n, m in results if 'error' not in m]:
        if p.exists():
            print(f'  {p}')


if __name__ == '__main__':
    main()
