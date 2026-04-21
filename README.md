# XMAGE CLI 采样工具

直接在 Huawei HarmonyOS 设备上跑 XMAGE 调色引擎。PC 发命令 + 图片 → 手机跑 XMAGE → PC 拉回结果。

## 目录文件

| 文件 | 作用 |
|---|---|
| `xmage.py` | Python 驱动脚本（主入口） |
| `xmage_cli.c` | C 源代码 |
| `build_cli.sh` | 重编脚本 |
| `params_1.csv` | 7 主题各一组示例参数 |
| `params_all.csv` | 36 组色卡参数 + 6 行 `random` 演示 |

## 前置要求

1. **Huawei HarmonyOS NEXT 手机**（测试机：Pura X VDE-AL00 / Kirin 9020 / HarmonyOS NEXT 6.0.0.130）
2. **hdc** 在 PATH（`hdc list targets` 能看到设备）
3. **Python 3** + **Pillow**（`pip install Pillow`）
4. 编译需要 **DevEco Studio 的 OHOS NDK**（默认 `C:\Program Files\Huawei\DevEco Studio\sdk\default\openharmony\native`）

## 快速开始

### 单张

```bash
python xmage.py in.jpg out.jpg --type 5 -T 0.5 -S 0.5 -L 0.5
```

`--type` 1..7：1=自然, 2=胶片, 3=电影, 4=动漫, 5=鲜艳, 6=明快, 7=黑白
`-T/-S/-L` 各 [0.0, 1.0]，`-q` JPEG 质量 1..100（默认 95）

### 批量（目录 × 参数 CSV）

```bash
python xmage.py --indir D:/raw_images --outdir samples/ --params params_all.csv
```

输出结构：

```
samples/
  <img_stem>/
    _原图.jpg              # resize 后未调色版本
    动漫545000.jpg         # 各色卡输出
    电影558020.jpg
    ...
    动漫545000_r01.jpg     # random 行扩展出的随机变体
    ...
  _errors.log              # 异常自动追加到这里
```

**断点续存**：已存在的输出自动跳过，Ctrl-C 后再跑会继续。

### params CSV 格式

每行 `type,T,S,L,name`，name 可省略（缺省 `t{type}_T..S..L..`）。中文 name 没问题。

```
4,0.55,0.4,0.6,动漫545000
3,0.55,0.6,0.9,电影558020
random
random
```

`random` 行：从 fixed 行里随机选一个 base，T/S/L 各加 ±0.15 扰动 clamp 到 [0,1]，type 跟 base 一致。文件名 `<base_label>_r{NN}.jpg`，每张图独立 roll，seed 由 `(img_stem, NN)` 决定 → 同图重跑参数稳定。

### 全网格扫描

```bash
python xmage.py in.jpg --outdir samples/ --grid
```

7 type × 4³(T,S,L) = 448 张。

## 重新编译

```bash
bash build_cli.sh
# 产出 aarch64-linux-ohos 二进制 xmage_cli
# 脚本首次跑时会自动 push 到设备 /data/local/tmp/xmage_cli
```

`OHOS_NDK=/your/ndk bash build_cli.sh` 覆盖默认路径。强制重推：`python xmage.py ... --repush`。

## 设备端的两个坑（已在 wrapper 自动绕过）

### 1. input width 必须 = 2048 或 4096

XtCode Gallery 路径的 OpenCL buffer alloc 硬编码了 stride。其他宽度 (2032, 2044, 2045, 2720 都试过) 触发：

```
GalleryApplyParams.1533  read cl_mem failed! ret: 182
[XtCodeProcessGallery]   ApplyParams failed
→ cli Start rc=29000199（有时还会写半个 buffer 出来 → 撕裂图）
```

`xmage.py` 的 `preprocess_input()` push 前自动 PIL resize 到 width=2048（保持比例，height align 8）。

### 2. service `image_process_host` 累积 NPU 状态泄漏

XtCode 内部跑 NPU 推理，调度到常驻 service `image_process_host`。**单 service 实例只能成功 init AIV context 约 16 次**，之后 hilog 报：

```
[CreateAiv]      Aiv(rgba_vig_u8) load error (1)
[XtCode init]    aiv create context failed!
ImageAlgoXtCode  Start XtCodeCreateGallery failed!!! ret=1
```

cli 全部 `Start rc=29000199`，service idle 退出后下次再用就恢复。`xmage.py` 每 12 次调用主动 `killall image_process_host` 重置。

## 已知问题

- **xmage_cli 在 `Start rc=0` 后 SIGSEGV**：atexit 阶段 libHuaweiImageEditor 的 finalizer 挂的，输出 jpg 已写完。wrapper 容忍这个退出码。
- **批量异常自动记录**：hdc / PIL / IO 异常不中断 batch，会写到 `<outdir>/_errors.log`（append 模式带时间戳），同时 `[skip]`（filter rc=29000199）跟 `[error]`（其他异常）汇总打印。

## 性能

- 2048×3072 JPG：单张 ~2 秒（hdc 往返 + 引擎处理）
- 4096×N：单张 ~6 秒（约 2048 的 4x）
- 默认 `PREPROC_WIDTH=2048` — 色卡 sampling 够用且快

## 架构

```
PC (xmage.py)
  │  PIL preprocess: resize input to width=2048 (XtStyle hard requirement)
  │  hdc file send in.jpg → /data/local/tmp/xmage_in.jpg
  │  every 12 calls: killall image_process_host  (service NPU state reset)
  │  hdc shell "LD_LIBRARY_PATH=...:photos/libs xmage_cli -i in.jpg -o out.jpg ..."
  ▼
Phone xmage_cli (C)
  │  OH_ImageSource → PixelmapNative
  │  OH_EffectFilter("XtStyle") + SetValue(FILTER_XTSTYLE_*)
  │  OH_ImageEffect_Start → 触发 libHuaweiImageEditor → libXTcode → NPU
  ▼
output pixelmap → JPEG → hdc file recv → PC
```
