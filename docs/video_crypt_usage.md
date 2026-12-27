# 安装与使用指南

## 本地安装

在任意 Python 环境中，通过本地路径以可编辑模式安装：

```bash
pip install -e /path/to/dataprocesser
```

或使用 uv：

```bash
uv pip install -e /path/to/dataprocesser
```

`-e`（editable）模式下，源码的修改会立即生效，无需重新安装。

安装后即可在任意项目中导入使用。

---

## video_crypt — 媒体文件加密/解密

### 格式和升级

在仓库中运行 `uv sync` 安装新增的 `cryptography>=47` 依赖。原有调用方式和 `.aes` 密钥文件继续有效。已有密钥时，跳过生成密钥的步骤。

- 批量和单文件加密都默认写入 VCF3。**旧版程序无法解密 VCF3**，请同步更新需要读取新文件的设备。
- 解密时逐文件识别 VCF3、VCF2 和 Legacy，同一目录可混放三种格式。旧文件无需转换。文件夹名沿用原有 AES-CBC 编码。
- VCF3 使用 OpenSSL 后端的 AES-256-GCM。文件名和每个内容块独立认证，空文件也会验证文件头及文件名。认证失败不会替换已有目标或删除源文件。
- 默认最多同时处理 4 个文件。多线程模式下，达到 100 MiB 的文件会额外使用一个预读线程，最多提前读取一块。设置 `use_multithreading=False` 或 `num_threads=1` 可关闭批量预读。单文件函数可传 `prefetch=False`。

### 快速开始

```python
from video_crypt import generate_and_save_key, mediatranscryption

# 1. 生成密钥（只需执行一次）
generate_and_save_key("/path/to/mykey.aes")

# 2. 加密
mediatranscryption(
    src_dir="/path/to/originals",
    dst_dir="/path/to/encrypted",
    key_path="/path/to/mykey.aes",
)

# 3. 解密
mediatranscryption(
    src_dir="/path/to/encrypted",
    dst_dir="/path/to/decrypted",
    encrypt=False,
    key_path="/path/to/mykey.aes",
)
```

### mediatranscryption 参数说明

| 参数 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `src_dir` | str | 必填 | 源目录路径 |
| `dst_dir` | str | 必填 | 目标目录路径 |
| `encrypt` | bool | `True` | `True`=加密，`False`=解密 |
| `delete_source` | bool | `False` | 逐文件处理成功后删除对应源文件，兼容模式也生效。预检不删除 |
| `mapping_pictures` | bool | `False` | 为 `True` 时，仅对视频文件生成映射 log，图片文件会复制到映射目录 |
| `use_multithreading` | bool | `True` | 是否使用多线程处理 |
| `num_threads` | int | `None` | 文件处理线程数，默认取 CPU 逻辑核心数和 4 中的较小值。预读线程另计 |
| `save_mapping` | bool | `False` | 是否在目标目录旁保存文件名映射 |
| `save_preview` | bool | `False` | 是否为视频文件生成缩略图网格 |
| `logging` | bool | `False` | 是否将映射写入 log 文件 |
| `rows` | int | 4 | 预览图网格行数 |
| `cols` | int | 4 | 预览图网格列数 |
| `preview_width` | int | 1980 | 预览图像素宽度，高度自动计算 |
| `previewOnly` | bool | `False` | 仅输出预览图，不输出加密文件 |
| `detached_prevew` | str | `None` | 将预览图输出到独立目录 |
| `key_path` | str | `None` | 密钥文件路径，`None` 使用默认位置（包目录下的 `vcrypt.aes`） |
| `allow_legacy_unpadded` | bool | `False` | 旧版密文的 padding 校验失败时，允许按无填充格式导出 |
| `dry_run` | bool | `False` | 只读预检，不建目录、不生成输出、不删除源文件 |
| `overwrite` | bool | `True` | 解密成功后默认替换同名文件，设为 `False` 时自动追加序号。加密行为不变 |

### 预检和重复解密

```python
from video_crypt import mediatranscryption

failures = mediatranscryption(
    src_dir="/path/to/encrypted",
    dst_dir="/path/to/decrypted",
    key_path="/path/to/mykey.aes",
    encrypt=False,
    allow_legacy_unpadded=False,
    dry_run=True,
    overwrite=True,
)
for path, error in failures:
    print(path, error)
```

预检和正式运行都返回失败项列表，每项为 `(路径, 异常)`。预检会报告旧版文件、名称调整和同名冲突。遇到无法解密的目录名，会记录失败并沿用原名继续检查子文件，无需交互。确认结果后将 `dry_run` 改为 `False` 即可正式处理。

- 加密预检检查输入可读性、密钥长度和输出路径，以等长随机名称模拟加密目录。映射和预览只检查路径及相关参数，不实际复制或生成预览。预检不能保证正式运行时的磁盘空间或写入一定成功。
- 解密预检会还原目录名和文件名。VCF3 逐块解密并认证全部内容，VCF2 读取全部密文校验 HMAC、末块填充和原始大小，Legacy 只检查末块填充。预检不会写出明文。
- 旧版有正常 padding 的文件可以直接解密。旧版没有完整性校验，padding 失败可能源于无填充或文件损坏，末尾恰好符合 padding 也无法可靠识别。只在确认来源后开启兼容模式。**同时开启 `delete_source=True` 会在兼容导出成功后删除源密文。**
- 批量和单文件解密默认覆盖同名文件，即使内容不同也会覆盖。程序先写同目录临时文件，成功后原子替换目标。多线程处理时需为每个临时文件预留空间。若要保留已有文件，设置 `overwrite=False`，新文件会自动追加序号，如 `文件名 (1).扩展名`。

### 密钥管理

```python
from video_crypt import generate_and_save_key, load_key

# 生成新密钥（文件已存在时会报错）
generate_and_save_key("/path/to/mykey.aes")
# 加载密钥（返回 bytes）
key = load_key("/path/to/mykey.aes")
```

不传 `key_path` 时，默认读取 `video_crypt/vcrypt.aes`。新密钥推荐默认的 32 字节，已有的 16、24、32 字节 AES 密钥均可使用。

### 单文件加密/解密

```python
from video_crypt import load_key, encrypt_file_with_name, decrypt_file_with_name

key = load_key("/path/to/mykey.aes")

# 加密单个文件
encrypt_file_with_name("/path/to/file.mp4", "/path/to/encrypted.bin", key)

# 解密单个文件（自动恢复原始文件名）
decrypt_file_with_name("/path/to/encrypted.bin", "/path/to/output_dir", key)
```

### VCF3 文件结构

整数采用大端序。固定头依次为魔数 `VCF3`（4 字节）、算法编号（1 字节，当前为 1）、随机盐（32 字节）、明文块大小（4 字节）、原始文件大小（8 字节）、UTF-8 文件名字节数（2 字节）。其后是加密文件名、各加密内容块，每条记录末尾均附带 16 字节的 GCM 标签。

每个文件使用 HKDF-SHA256 从原密钥和随机盐派生 32 字节密钥，`info` 为 `video_crypt:VCF3:AES-256-GCM`。每条记录使用完整固定头作为附加认证数据，12 字节 nonce 为大端记录序号，文件名用 0，内容块从 1 递增。默认块大小为 1 MiB，单文件加密参数 `chunk_size` 沿用平方字节计法，按 16 字节对齐，最大 16 MiB。解密自动使用文件头中的块大小。

### 文件夹名加密/解密

```python
from video_crypt import load_key, encrypt_folder_name, decrypt_folder_name

key = load_key("/path/to/mykey.aes")

# 加密文件夹名（返回 URL 安全的 Base64 字符串）
enc_name = encrypt_folder_name("我的文件夹", key)
# 例如 → "7HX9v2Jk4PZRmnBcKtEySQABcdEfghIj"

# 解密
original = decrypt_folder_name(enc_name, key)
```

### 文件名哈希

```python
from video_crypt import string_to_hash

# 将任意文件名转为固定长度的十六进制哈希
hash_str = string_to_hash("视频文件.mp4")       # 32 字符（默认）
hash_str = string_to_hash("视频文件.mp4", 16)   # 16 字符
# 最大支持 64 字符
```

---

## video_preview — 视频预览图生成

```python
from video_preview import generate_video_preview, generate_previews_for_directory, is_video_file

# 为单个视频生成缩略图网格
generate_video_preview(
    video_path="/path/to/video.mp4",
    output_path="/path/to/preview.png",
    rows=4,
    cols=4,
    preview_width=1980,
)

# 批量生成整个目录的视频预览
generate_previews_for_directory(
    src_dir="/path/to/videos",
    dst_dir="/path/to/previews",
    rows=4,
    cols=4,
    preview_width=1980,
)

# 判断文件是否为视频
is_video_file("clip.mp4")   # True
is_video_file("photo.jpg")  # False
```

---

## 在其他项目的 pyproject.toml 中引用

如果其他项目也使用 uv/pip 管理依赖，可以在 `pyproject.toml` 中声明：

```toml
[project]
dependencies = [
    "dataprocesser @ file:///Users/liutie/projects/dataprocesser",
]
```

或通过相对路径（项目需在同一文件系统上）：

```toml
[project]
dependencies = [
    "dataprocesser @ file://../dataprocesser",
]
```
