"""
XMAGE sampling helper — run xmage_cli on-device via hdc.

Prerequisites:
    - hdc on PATH
    - phone connected (`hdc list targets` non-empty)
    - xmage_cli binary built via build_cli.sh and on the device at /data/local/tmp/xmage_cli
      (the script will push it automatically if missing or --repush given)

Usage (single shot):
    python xmage.py in.jpg out.jpg --type 5 -T 0.5 -S 0.5 -L 0.5

Usage (single image × grid):
    python xmage.py in.jpg --outdir samples/ --grid

Usage (single image × param csv):
    python xmage.py in.jpg --outdir samples/ --params params.csv
    # params.csv: type,T,S,L[,name]

Usage (directory of images × param csv, resumable):
    python xmage.py --indir D:/raw_image_final --outdir samples/ --params params.csv
    # outputs to samples/<img_stem>/<name>.jpg
    # already-existing outputs are skipped → safe to interrupt & resume

Design notes:
    - Input is pushed to device once (kept at /data/local/tmp/xmage_in.jpg).
    - CLI is pushed once unless --repush.
    - Each run calls `hdc shell xmage_cli ...` then `hdc file recv` for the output.
    - CLI still SIGSEGVs on exit after successful save. Ignored — output is written.
"""
import argparse
import csv
import os
import random as _rand
import shutil
import subprocess
import sys
import tempfile
import time
from itertools import product
from pathlib import Path

from PIL import Image

DEVICE_CLI = '/data/local/tmp/xmage_cli'
DEVICE_IN = '/data/local/tmp/xmage_in.jpg'
DEVICE_OUT_DIR = '/data/local/tmp/xmage_out'

TYPES = {
    1: 'ORIGIN',
    2: 'FUJI',
    3: 'ROMANTIC',
    4: 'ANIME',
    5: 'VIVID',
    6: 'BRIGHT',
    7: 'GRAY',
}


def hdc(*args, check=True, timeout=60):
    env = {**os.environ, 'MSYS_NO_PATHCONV': '1'}
    r = subprocess.run(['hdc', *args], env=env, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f'hdc {args} failed: {r.stdout} {r.stderr}')
    return r


def winpath(p):
    return str(Path(p).resolve())


def device_has(path):
    r = hdc('shell', f'[ -f {path} ] && echo YES || echo NO', check=False)
    return 'YES' in r.stdout


def push(local, remote):
    hdc('file', 'send', winpath(local), remote)


def pull(remote, local):
    Path(local).parent.mkdir(parents=True, exist_ok=True)
    hdc('file', 'recv', remote, winpath(local))


def ensure_cli(cli_path, repush=False):
    if repush or not device_has(DEVICE_CLI):
        print(f'pushing cli {cli_path} → {DEVICE_CLI}')
        push(cli_path, DEVICE_CLI)
        hdc('shell', f'chmod +x {DEVICE_CLI}')


_PREPROC_TMP = Path(tempfile.gettempdir()) / 'xmage_preproc.jpg'


PREPROC_WIDTH = 2048  # XtCode Gallery 接受 2048/4096; 其他宽度触发 read cl_mem fail.
                      # 2048 比 4096 快 ~4x (像素数 1/4) 且色卡 sampling 够用.


def preprocess_input(input_jpg):
    """XtCode Gallery 路径硬性要求 input width = 2048 或 4096.
    其他 width 触发 OpenCL 'read cl_mem failed ret=182' (ApplyParams failed),
    或者写出 stride 错位的撕裂 buffer.
    Resize 保持 aspect ratio, height align 到 8. 返回实际要 push 的 jpg 路径.
    """
    im = Image.open(input_jpg)
    w, h = im.size
    if w == PREPROC_WIDTH and h % 8 == 0:
        return input_jpg
    target_w = PREPROC_WIDTH
    target_h = round(h * target_w / w)
    target_h -= target_h % 8
    print(f'  [preproc] {w}x{h} → {target_w}x{target_h}')
    im.resize((target_w, target_h), Image.LANCZOS).save(_PREPROC_TMP, quality=95)
    return str(_PREPROC_TMP)


def ensure_input(input_jpg, save_orig_to=None):
    """preprocess + push to device. 如果给了 save_orig_to, 把 resize 后的 2048 原图 copy 一份过去."""
    actual = preprocess_input(input_jpg)
    print(f'pushing input {actual} → {DEVICE_IN}')
    push(actual, DEVICE_IN)
    hdc('shell', f'mkdir -p {DEVICE_OUT_DIR}')
    if save_orig_to is not None:
        save_orig_to = Path(save_orig_to)
        if not save_orig_to.exists():
            save_orig_to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(actual, str(save_orig_to))
            print(f'  [save] {save_orig_to.name}')


def ensure_outdir_only():
    hdc('shell', f'mkdir -p {DEVICE_OUT_DIR}')


_LD_PATH_CACHE = None


def detect_ld_path():
    """device 上 find libHuaweiImageEditor.so + libturbojpeg.so, 拼成 LD_LIBRARY_PATH.
    photobrowser 的 bundle 路径带版本号 (v60100207, v60100669 等), 不能硬编码.
    Mate 80 Pro 把两个 so 都放在 photobrowser 包里; Pura X 把它们分在 photobrowser + photos 两个包.
    """
    global _LD_PATH_CACHE
    if _LD_PATH_CACHE is not None:
        return _LD_PATH_CACHE
    r = hdc('shell',
            'find /data/app/el1/bundle/public '
            '\\( -name libHuaweiImageEditor.so -o -name libturbojpeg.so \\) 2>/dev/null',
            check=False)
    dirs = []
    seen = set()
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line.endswith('.so'): continue
        d = line.rsplit('/', 1)[0]
        # 优先 browserlibrary 目录, 其他相同 .so 跳过
        if d in seen: continue
        seen.add(d); dirs.append(d)
    if not dirs:
        raise RuntimeError('libHuaweiImageEditor.so / libturbojpeg.so 在设备上找不到 — 检查华为相册是否已安装')
    _LD_PATH_CACHE = ':'.join(dirs)
    print(f'[detect] LD_LIBRARY_PATH = {_LD_PATH_CACHE}')
    return _LD_PATH_CACHE


def reset_service():
    """kill image_process_host 让下一次 cli 调用拉起新 service 实例.
    根因: 单 service 实例只能成功 init XtCode/AIV ~16 次后 NPU 资源耗尽,
    后续全部 'Aiv load error (1)' → cli Start rc=29000199.
    """
    hdc('shell', 'killall image_process_host', check=False)
    time.sleep(1.0)


def run_one(t, T, S, L, out_local, quality=95):
    """返回 True = 成功, False = filter 跑挂 (rc=29000199) 跳过这组参数."""
    remote_out = f'{DEVICE_OUT_DIR}/t{t}_T{T}_S{S}_L{L}.jpg'
    # 避免拉到上一次的旧文件
    hdc('shell', f'rm -f {remote_out}', check=False)
    # LD_LIBRARY_PATH 让 OHOS linker 全局找到 libturbojpeg.so + libHuaweiImageEditor.so.
    # bundle 路径带版本号 (v60100207, v60100669 等), 第一次跑时自动 detect.
    ld = detect_ld_path()
    cmd = (f'LD_LIBRARY_PATH={ld}:$LD_LIBRARY_PATH {DEVICE_CLI} -i {DEVICE_IN} -o {remote_out} '
           f'--type {t} -T {T} -S {S} -L {L} -q {quality}')
    # xmage_cli SIGSEGVs on exit — tolerate nonzero return as long as file is written
    hdc('shell', cmd, check=False)
    if not device_has(remote_out):
        # XtStyle filter 对某些参数组合 Start rc=29000199 — 跳过这组, 继续 batch
        return False
    pull(remote_out, out_local)
    return True


def grid_params():
    # vals = [0.0, 0.25, 0.5, 0.75, 1.0]
    vals = [0.1, 0.35, 0.6, 0.85]
    for t in range(1, 8):
        for T, S, L in product(vals, vals, vals):
            yield t, T, S, L


def load_params(csv_path):
    """读 CSV. 普通行 -> ('fixed', t, T, S, L, name).
    'random' 行 -> ('random',) — 后续 expand_params 时随机选一个 fixed 做 base + 扰动.
    """
    entries = []
    with open(csv_path, encoding='utf-8') as f:
        for row in csv.reader(f):
            if not row or row[0].startswith('#'): continue
            head = row[0].strip().lower()
            if head == 'random':
                entries.append(('random',))
                continue
            t = int(row[0]); T, S, L = float(row[1]), float(row[2]), float(row[3])
            name = row[4] if len(row) > 4 else f't{t}_T{T}_S{S}_L{L}'
            if not name.lower().endswith('.jpg'):
                name += '.jpg'
            entries.append(('fixed', t, T, S, L, name))
    return entries


def expand_params(entries, img_stem, jitter=0.15):
    """yields (t, T, S, L, name) for one image.
    - fixed entries: 原样输出
    - random entries: seed=f'{img_stem}|r{NN}' 选 base + 在 T/S/L 各加 [-jitter, +jitter] 扰动.
      文件名 <base_label>_r{NN}.jpg, 既标 base 色卡又标 random 序号. 同图重跑可复现.
    """
    fixed = [e for e in entries if e[0] == 'fixed']
    if not fixed and any(e[0] == 'random' for e in entries):
        raise SystemExit('CSV 里有 random 行但没有 fixed 行可作为 base')
    random_idx = 0
    for entry in entries:
        if entry[0] == 'fixed':
            _, t, T, S, L, name = entry
            yield t, T, S, L, name
        else:
            random_idx += 1
            rng = _rand.Random(f'{img_stem}|r{random_idx}')
            _, bt, bT, bS, bL, bname = rng.choice(fixed)
            T = max(0.0, min(1.0, bT + rng.uniform(-jitter, jitter)))
            S = max(0.0, min(1.0, bS + rng.uniform(-jitter, jitter)))
            L = max(0.0, min(1.0, bL + rng.uniform(-jitter, jitter)))
            base_label = bname[:-4] if bname.lower().endswith('.jpg') else bname
            yield bt, round(T, 3), round(S, 3), round(L, 3), f'{base_label}_r{random_idx:02d}.jpg'


def main():
    ap = argparse.ArgumentParser(description='XMAGE sampling helper')
    ap.add_argument('input', nargs='?', help='input JPG path (single-shot mode)')
    ap.add_argument('output', nargs='?', help='output JPG path (single-shot mode)')
    ap.add_argument('--indir', help='batch mode: input directory (scans *.jpg/*.jpeg)')
    ap.add_argument('--cli', default=str(Path(__file__).parent / 'xmage_cli'),
                    help='local xmage_cli binary (default: next to this script)')
    ap.add_argument('--repush', action='store_true', help='force re-push cli binary to device')
    ap.add_argument('--type', type=int, default=5, help='XtCode type 1..7 (default 5=VIVID)')
    ap.add_argument('-T', type=float, default=0.5, help='temperature 0..1')
    ap.add_argument('-S', type=float, default=0.5, help='saturation 0..1')
    ap.add_argument('-L', type=float, default=0.5, help='lightshadow 0..1')
    ap.add_argument('-q', '--quality', type=int, default=95, help='jpeg quality 1..100')
    ap.add_argument('--outdir', help='batch mode: output dir for grid/params')
    ap.add_argument('--grid', action='store_true', help='batch mode: scan full 7×4³=448 grid')
    ap.add_argument('--params', help='batch mode: csv of (type,T,S,L[,name]) tuples')
    args = ap.parse_args()

    if not Path(args.cli).exists():
        sys.exit(f'cli binary not found: {args.cli}\nrun build_cli.sh first')

    batch = args.grid or args.params
    if batch and not args.outdir:
        sys.exit('--outdir required with --grid/--params')
    if not batch and not (args.input and args.output):
        sys.exit('single-shot mode needs <input> <output>; batch mode needs --outdir + --grid/--params')
    if args.indir and not batch:
        sys.exit('--indir only valid in batch mode (--grid or --params)')
    if batch and not args.indir and not args.input:
        sys.exit('batch mode needs either <input> (single image) or --indir (multiple)')

    # collect input images
    if args.indir:
        indir = Path(args.indir)
        if not indir.is_dir():
            sys.exit(f'--indir not a directory: {indir}')
        images = sorted([p for p in indir.iterdir()
                         if p.suffix.lower() in ('.jpg', '.jpeg')])
        if not images:
            sys.exit(f'no jpg/jpeg found in {indir}')
    else:
        if not Path(args.input).exists():
            sys.exit(f'input not found: {args.input}')
        images = [Path(args.input)] if batch else None

    ensure_cli(args.cli, args.repush)

    if not batch:
        # single-shot: keep original behavior
        ensure_input(args.input)
        run_one(args.type, args.T, args.S, args.L, args.output, args.quality)
        print(f'saved → {args.output}')
        return

    # batch mode
    outdir = Path(args.outdir); outdir.mkdir(parents=True, exist_ok=True)
    ensure_outdir_only()

    # build param list. fixed 行直接展开, random 行按 image 各自 roll.
    if args.grid:
        fixed_param_list = [(t, T, S, L, f't{t}_{TYPES[t]}_T{T}_S{S}_L{L}.jpg')
                            for (t, T, S, L) in grid_params()]
        param_entries = [('fixed', *p) for p in fixed_param_list]
    else:
        param_entries = load_params(args.params)
    n_fixed = sum(1 for e in param_entries if e[0] == 'fixed')
    n_random = sum(1 for e in param_entries if e[0] == 'random')

    # build (img, t, T, S, L, local_out) tasks. outer loop = image, inner = params
    # → 同一张图连续跑完所有 params, 减少 push 次数
    tasks_all = []
    for img in images:
        img_outdir = outdir / img.stem
        img_outdir.mkdir(parents=True, exist_ok=True)
        for t, T, S, L, name in expand_params(param_entries, img.stem):
            tasks_all.append((img, t, T, S, L, img_outdir / name))

    # 断点续存: 过滤掉已存在的输出
    tasks = [x for x in tasks_all if not x[5].exists()]
    already = len(tasks_all) - len(tasks)
    print(f'{len(images)} images × ({n_fixed} fixed + {n_random} random) params = {len(tasks_all)} outputs total')
    print(f'  {already} already exist → skip; {len(tasks)} pending')
    if not tasks:
        print('nothing to do')
        return

    t0 = time.time()
    skipped = []
    errors = []
    error_log = outdir / '_errors.log'
    CHUNK = 12  # service 撑得住 ~16, 留 buffer
    current_img = None
    for i, (img, t, T, S, L, local_out) in enumerate(tasks, 1):
        try:
            if i > 1 and (i - 1) % CHUNK == 0:
                print(f'  [reset] killing image_process_host (chunk boundary)')
                reset_service()
            if img != current_img:
                ensure_input(str(img), save_orig_to=local_out.parent / '_原图.jpg')
                current_img = img
            print(f'[{i}/{len(tasks)}] {img.name} | t={t} T={T} S={S} L={L} → {local_out.parent.name}/{local_out.name}')
            if not run_one(t, T, S, L, str(local_out), args.quality):
                print(f'  [skip] filter returned no output (XtStyle bug on this param combo)')
                skipped.append((img.name, t, T, S, L))
        except KeyboardInterrupt:
            raise  # 让用户能 Ctrl-C 停下
        except Exception as e:
            msg = f'{img.name} t={t} T={T} S={S} L={L} → {local_out.parent.name}/{local_out.name} | {type(e).__name__}: {e}'
            print(f'  [error] {msg}')
            errors.append(msg)
            current_img = None  # ensure_input 可能没成功, 下一张图强制重推
    print(f'done {len(tasks)-len(skipped)-len(errors)}/{len(tasks)} samples in {time.time()-t0:.1f}s → {outdir}')
    if skipped:
        print(f'skipped {len(skipped)} (filter internal bug):')
        for img_name, t, T, S, L in skipped[:20]:
            print(f'  {img_name} t={t} T={T} S={S} L={L}')
        if len(skipped) > 20:
            print(f'  ... and {len(skipped)-20} more')
    if errors:
        with open(error_log, 'a', encoding='utf-8') as f:
            f.write(f'--- run at {time.strftime("%Y-%m-%d %H:%M:%S")} ---\n')
            for msg in errors:
                f.write(msg + '\n')
        print(f'errored {len(errors)}, appended to {error_log}')
        for msg in errors[:10]:
            print(f'  {msg}')
        if len(errors) > 10:
            print(f'  ... and {len(errors)-10} more')


if __name__ == '__main__':
    main()
