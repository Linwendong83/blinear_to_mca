# B_LINEAR -> MCA 转换器

## 依赖

```bash
pip install zstandard lz4 xxhash
```

## 用法

单文件：

```bash
python blinear_to_mca.py <输入文件> [输出.mca 或输出目录]
```

目录批量：

```bash
python blinear_to_mca.py <输入目录> [输出目录] --recursive
```

可选参数：

- `--zlib-level 0-9`：输出 MCA 的 zlib 压缩级别（默认 `6`）
- `--strict`：遇到错误时立即停止

## 说明

- 本脚本按你提供的 `BufferedLinearRegionFile` 结构实现：
  - 主文件头：`MASTER_FILE_SUPER_BLOCK + version(2)`
  - 块数据：`zstd` 容器内每块 `int size + sector bytes`
  - 每块 sector bytes：`int originalLen + lz4(data)`
  - 解压后：`int rawLen + long timestampMs + int xxhash32 + rawChunkNBT`
- 输出为标准 Anvil `.mca`（压缩类型 `2` / zlib）。
