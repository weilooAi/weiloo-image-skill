# Weiloo Image Skill

## 安装

在 Codex 中复制并发送：

```text
安装这个 Skill：
https://github.com/weilooAi/weiloo-image-skill
```

在 WorkBuddy、workbuddy、workBuddy 或 WORKBUDDY 中复制并发送：

```text
在 WorkBuddy 安装这个 Skill：
https://github.com/weilooAi/weiloo-image-skill
```

### 安装依赖与升级

使用 Python 3.11 或更高版本。安装或更新时同步整个 Skill 目录，保留当前任务目录和用户配置。新安装建议使用目录名 `weiloo-image`。在同一个 Python 环境执行以下命令，核对实际加载的脚本版本。

```bash
python -m pip install -r "<Skill 目录>/requirements.txt"
python "<Skill 目录>/scripts/imagegen.py" --version
python "<Skill 目录>/scripts/imagegen.py" --capabilities
```

1.1.0 使用 Pillow 检查原图和返回图片。版本与本地能力查询均无需 API Key，不会发起网络请求。

## 配置

首次使用会提示输入 Weiloo API Key。输入一次后会自动保存，之后不需要修改配置文件、设置环境变量或使用命令行。

也可以让助手运行 Skill 的配置流程。不要把真实 API Key 直接写在安装消息、命令历史或 Git 仓库里。

默认服务：`https://ai.weiloo.com/v1`

默认模型：`gpt-image-2.5`

## 使用

### 生成图片

在 Codex 中输入：

```text
$weiloo-image 一只宇航员猫，漂浮在月球表面，写实摄影风格
```

在 WorkBuddy 中输入：

```text
/weiloo-image 一只宇航员猫，漂浮在月球表面，写实摄影风格
```

图片会保存到当前任务的 `outputs/` 文件夹。默认文件名由时间和随机编号组成。脚本按实际格式保存为 PNG、JPEG 或 WebP，`--output` 的后缀会随格式调整，请以脚本返回路径为准。已有文件不会覆盖。

使用 `--prompt-stdin` 可从标准输入读取 UTF-8 提示词。默认请求尺寸为 1024×1024，`--size 宽x高` 每边至少 64 像素，最多 4000 万像素。服务端接受的尺寸以实际模型为准。

### 根据附件编辑图片

先在对话中上传一到四张图片，再说明要怎样修改。支持静态 PNG、JPEG 和 WebP，每张最多 20 MiB，合计最多 40 MiB。输入与输出每张最多 4000 万像素。第一张图片默认是主体，后面的图片默认只作参考。

Codex 示例：

```text
$weiloo-image 保留第一张图的主体；第二张图只参考夜景背景；第三张图只参考金属材质。不要添加文字。
```

WorkBuddy 示例：

```text
/weiloo-image 保留第一张图的主体；第二张图只参考夜景背景；第三张图只参考金属材质。不要添加文字。
```

如果当前对话没有提供可读的本地附件路径，Skill 会如实说明不能以原图编辑，不会生成一张相似的新图并说它是编辑结果。生成结果由服务端返回，尺寸可能与请求尺寸不同。

## 图片失败

生成或编辑失败后会留下本地诊断报告。可输入：

```text
Codex：$weiloo-image 为什么生成失败
WorkBuddy：/weiloo-image 为什么生成失败
```

诊断只检查本地配置和模型接口，不会重新生成或重新编辑图片。

如果报告显示 HTTP `504`，不要立刻再次生成。Skill 的图片请求本地 HTTP 等待参数是 300 秒，但 `504` 是服务端或中间网关可能更早返回的状态，不能证明后台任务已经失败。请先在 Weiloo 服务后台确认是否已经有结果，再决定是否重新提交。

### 恢复本地结果

脚本会在提交前检查输出目录和单图目标冲突。取得并验证完整图片后，如果写入目标失败，会尝试保存至当前任务的 `outputs/recovery/<job-id>/`。报告中有恢复编号时可在原任务目录执行以下命令。

```bash
python "<Skill 目录>/scripts/imagegen.py" --recover <job-id> --output restored.png
```

恢复会检查清单、SHA-256 和图片内容，跳过网络请求和配置读取。多张图片按顺序添加编号。恢复成功后副本仍保留，确认交付后可按需清理。目录不可写或磁盘已满时可能无法保留副本。没有恢复编号时请根据失败阶段和请求标识核对后台任务。

## 多图交付

默认只保存服务响应中的第一张候选图。用户明确要求“全部候选图”“多张方案”或“把每张都发来”时，Skill 会使用多图交付模式：

```text
$weiloo-image 给我全部候选图：一只宇航员猫，漂浮在月球表面，写实摄影风格
```

脚本会以 `--delivery all` 保存当前服务响应中的全部候选图，并输出 `IMAGE_PATHS=` 路径数组。宿主应按数组顺序上传或展示。

多图交付一次最多 4 张，总图片大小最多 80 MiB。单张图片最多 50 MiB。图片接口 JSON 上限按 80 MiB 图片的 Base64 容量加 2 MiB 元数据计算，约 108.67 MiB。两种模式均需读取完整响应。候选图数量或总大小超过上限时，脚本会停止本次交付，不会输出不完整的候选集合。

`--delivery all` 交付服务当前响应中已有的全部候选图；服务端是否生成多张候选图由其自身能力决定。

## 适配器行为

API 使用 HTTPS 并拒绝重定向。图片下载仅允许公网 HTTPS 443 地址，每次重定向重新校验，最多 4 跳。直连时绑定已校验的 IP。使用系统代理时还需信任代理的最终域名解析。私网 CDN 请改用内联响应。

该 Skill 兼容内联 `b64_json` 和图片 URL 两类响应。默认模式输出 `IMAGE_PATH=`，表示第一张图片已保存到本地任务目录；多图模式输出 `IMAGE_PATHS=`，表示全部候选图已按数组顺序保存。

图片已保存到本地不代表消息平台、网页或其他宿主已经完成上传或展示。宿主完成上传或发送后才能向用户报告交付完成；宿主上传失败应单独报告为交付失败。

生成或编辑失败时，`DIAGNOSTIC_REPORT=` 会记录失败阶段、错误代码和本地交付状态。常见错误代码包括：

- `response_body_too_large`：服务响应超过本地适配器的 JSON 上限。
- `image_file_too_large`：单张图片超过允许大小。
- `delivery_candidate_limit_exceeded`：候选图数量超过多图交付上限。
- `delivery_total_size_exceeded`：候选图总大小超过多图交付上限。

不同失败阶段需要分别处理，不应统一显示为“生成失败”。
