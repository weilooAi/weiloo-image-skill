# Weiloo Image Skill

在 Codex 或 WorkBuddy 里用中文生成图片、修改附件，或让多张参考图分别控制主体、背景和材质。生成结果默认保存在**当前任务目录的 `outputs/`**。

## 快速上手

### 1. 安装或更新

在 Codex 或 WorkBuddy 的对话框里复制以下内容。如果已经装过，更新已有目录即可。

```text
请从 https://github.com/Daki-l/weiloo-image-skill 安装或更新 weiloo-image。
使用 Python 3.11 或更高版本，安装 requirements.txt 里的依赖。
完成后用 --version 检查实际安装的脚本，保留我的现有配置。
```

本指南适用于 **1.2.0**。首次生成会提示输入 Weiloo API Key，通过本机配置流程输入一次即可。不要将密钥放入安装消息或命令参数。默认接口为 `https://ai.weiloo.com/v1`，默认模型为 `gpt-image-2.5`。

### 2. 生成第一张图片

**Codex** 使用 `$weiloo-image`。

```text
$weiloo-image 生成一张方形产品照。蓝色搪瓷杯，右侧杯柄，杯身一颗白色五角星，浅灰背景，自然窗光。
```

**WorkBuddy** 使用 `/weiloo-image`。

```text
/weiloo-image 生成一张方形产品照。蓝色搪瓷杯，右侧杯柄，杯身一颗白色五角星，浅灰背景，自然窗光。
```

### 3. 按用途选择示例

下面每条都可以单独发送。在 WorkBuddy 里把开头的 `$` 换成 `/` 即可。

**一次生成两张横版方案**

```text
$weiloo-image 生成两张 3:2 横版旅行插画。黄色火车驶过湖畔石桥，蓝绿色丝网版画风格，构图各不相同。两张都给我。
```

**竖版中文海报**

```text
$weiloo-image 做一张 2:3 竖版海报。第一行只写“山野咖啡”，第二行只写“周末市集”。下方画山峦和咖啡壶，蓝橙双色，不添加其他文字。
```

**指定交付文件的像素尺寸**

```text
$weiloo-image 生成一个蓝色咖啡杯头像，最终文件必须是 512×512 像素，保留原图。
```

**只修改一处**。先上传一张图片，再发送以下内容。

```text
$weiloo-image 只把杯子正面的白色五角星改为黄色。保留杯子的颜色、右侧手柄、拍摄角度和背景。
```

**用多张图片分别控制画面元素**。按顺序上传附件，再说明各图的用途。

```text
$weiloo-image 第一张是杯子主体，保留外观和图案。第二张只参考落日背景，第三张的圆点纹理用在餐垫上，第四张的条纹用在右侧礼盒上。不要添加文字。
```

支持 1–4 张静态 PNG、JPEG 或 WebP，每张最多 20 MiB，输入合计最多 40 MiB。宿主需要提供可读的本地附件路径。如果无法读取，请重新附上原图或提供明确的本地绝对路径。

## 选数量、比例和尺寸

| 想要的结果 | 在对话中怎么说 | 脚本选项 |
|---|---|---|
| 一张图片 | 生成一张 | 默认保存第一张 |
| 一次请求两种方案 | 生成两张，都给我 | `--count 2` |
| 把服务已有的候选图都保存 | 给我全部候选图 | `--delivery all` |
| 方图、横图或竖图 | 指定 1:1、3:2 或 2:3 | `--aspect-ratio 3:2` |
| 指定服务端请求尺寸 | 按 1536×1024 请求 | `--size 1536x1024` |
| 指定最终文件尺寸 | 最终导出 1200×800 像素 | `--exact-size 1200x800` |

**两张方案**仅对默认 Weiloo 模型的文生图开放。脚本一次提交 `n=2`，服务可能按图片数量计费。实际返回数量有差异时会提示，并保存收到的全部候选图，不会自动补单。编辑时可使用 `--delivery all`，它不改变生成数量。一次最多交付 4 张，每张最多 50 MiB，合计最多 80 MiB。

**请求尺寸与导出尺寸**可分开设置。默认模型的预设和实测样例如下。

| 比例 | 请求尺寸 | 文生图实测返回 |
|---|---|---|
| 1:1 | 1024×1024 | 1254×1254 |
| 3:2 | 1536×1024 | 1536×1024 |
| 2:3 | 1024×1536 | 1024×1536 |

`--size` 和 `--aspect-ratio` 二选一。若只给出 `--exact-size`，默认模型会对 3:2、2:3 选取对应预设，其他比例默认请求方图。宽屏尺寸可搭配相近的构图比例，例如 `--aspect-ratio 3:2 --exact-size 1920x1080`。自定义服务或模型请直接指定 `--size`。

本地导出使用等比缩放，不裁切画面。比例不一致时居中补透明边。需要调整时保存 PNG 成品，并用 `-original` 后缀保留原始文件。尺寸已经一致时直接交付原文件。请求和导出尺寸每边至少 64 像素，单张图片最多 4000 万像素。

## 命令行使用

日常使用可直接在对话中操作。以下命令供手动安装、脚本集成和故障排查使用。请在希望保存图片的任务目录执行，将 `<Skill 目录>` 替换为实际安装目录。

### 安装依赖、检查版本和更换密钥

```bash
python -m pip install -r "<Skill 目录>/requirements.txt"
python "<Skill 目录>/scripts/imagegen.py" --version
python "<Skill 目录>/scripts/imagegen.py" --capabilities
```

版本和能力查询不访问网络。需要重新输入密钥时执行以下命令，配置保存在 `~/.codex/weiloo-image/config.json`。

```bash
python "<Skill 目录>/scripts/imagegen.py" --configure
```

### 生成、编辑与导出

下列各行都是独立的图片请求，按需选择一条运行。自定义输出路径时请使用尚未占用的文件名。

```bash
python "<Skill 目录>/scripts/imagegen.py" --prompt "黄色火车驶过湖畔石桥" --count 2 --aspect-ratio 3:2 --output outputs/train.png --metadata
python "<Skill 目录>/scripts/imagegen.py" --prompt "蓝色咖啡杯头像" --exact-size 512x512 --output outputs/avatar.png --metadata
python "<Skill 目录>/scripts/imagegen.py" --prompt "保留第一张的杯子，第二张只参考背景" --image "<主体图绝对路径>" --image "<背景图绝对路径>" --delivery all --metadata
```

第一条收到两张 PNG 时会生成 `train-1.png` 和 `train-2.png`。第二条需要缩放时会生成 `avatar.png` 和原图 `avatar-original.png`。原始扩展名由图片内容决定。长提示词可通过 `--prompt-stdin` 从标准输入读取 UTF-8 文本。

### 读取脚本结果

等待脚本退出，逐行解析标记后面的 JSON。文件路径使用脚本实际返回的值。

| 标记 | 内容 |
|---|---|
| `IMAGE_PATH=` | 一张成品的绝对路径 |
| `IMAGE_PATHS=` | 按顺序排列的成品路径数组 |
| `IMAGE_METADATA=` | 指定 `--metadata` 后追加的 JSON，包含请求尺寸、数量、耗时和每张图片的信息 |
| `DIAGNOSTIC_REPORT=` | 诊断报告路径 |

元数据中，`requested_size` 是发给服务的尺寸，`images[].actual_size` 是收到的尺寸，`images[].output_size` 是最终交付尺寸。通过 `original_path` 和 `path` 可以找到原图和成品。宿主上传失败时，可直接重新发送本地成品。

## 失败排查与恢复

遇到问题先看当次诊断报告中的失败阶段、错误代码、请求标识和恢复编号。在对话中发送 `$weiloo-image 为什么生成失败`，或在 WorkBuddy 发送 `/weiloo-image 为什么生成失败`。环境诊断只检查配置和模型列表。

| 遇到的情况 | 建议操作 |
|---|---|
| 缺少 Pillow 或找不到新选项 | 使用运行脚本的同一个 Python 安装依赖，核对 `--version` 和路径 |
| 图片接口返回 401 | 核对 Weiloo 密钥，必要时使用 `--configure` |
| 下载地址返回 401 或 403 | 核对图片链接授权和有效期 |
| HTTP 504、连接中断或请求超时 | 先到 Weiloo 后台核对任务，避免重复扣费。网关可能早于本地 300 秒等待参数返回 |
| 写入失败且有恢复编号 | 在原任务目录按下方命令恢复，或告诉助手“用报告里的恢复编号恢复本地图片，不要重新生成” |
| 图片已保存但宿主没有展示 | 使用成功标记中的文件路径重新交付 |

```bash
python "<Skill 目录>/scripts/imagegen.py" --diagnose
python "<Skill 目录>/scripts/imagegen.py" --recover <恢复编号> --output outputs/restored.png --metadata
```

恢复时将 `<恢复编号>` 换成报告中的 `job-…`。如仍需精确导出，重新附加 `--exact-size`。恢复会校验本地副本，不读取密钥或请求图片接口。副本保留在 `outputs/recovery/`，确认交付后可按需清理。磁盘已满时可能无法建立副本。

### 传输限制

支持 `b64_json` 和图片 URL。图片接口 JSON 上限约 108.67 MiB，单图和多图模式都要读取完整响应。API 使用 HTTPS 并拒绝重定向。下载只允许公网 HTTPS 443，每次重定向重新检查地址，最多四跳。使用系统代理时需信任代理的最终域名解析。
