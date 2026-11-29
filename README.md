## 日常水印审核

桌面「商品图片审核」中的 **水印工作台**，以及项目根目录的 **水印标注与复测.cmd**，都会打开本机审核页。识图发现的新样式进入「发现新水印」。在商品原图上确认范围、选择仅原图或同店复用，可以直接确认，也可以涂画笔画后保存。「重审记录」显示已派单商品及图片回读结果。详见[操作说明](docs/global-watermark-flow.md)。

> 0.2.39：[分级视觉请求](docs/staged-vision.md)用于所有商品视觉审核请求：六字段初审 → 有需要再规划去水印 → 实际候选复核。

> 0.2.38：现有去水印失败后默认尝试一次[OCR编号备选](docs/ocr-watermark-fallback.md)，共享最多两轮本地尝试，实际质量复核通过才放行。

0.2.38 已接入[先本地试修，再审核保护效果](docs/overlap-trial-review.md)：保护重叠不直接挡住候选，原标注保留用于实际质量复核，只有复核通过才允许保存。

0.2.36 支持视觉初审最多3次受限重试，自动反馈缺字段/多字段原因并保留原响应；见 [视觉初审重试](docs/vision-retries.md)。

0.2.35 默认优先复用旧成功方案的重复字形匹配与有限印刷重建；保留实际候选质量复核。见 [默认精细字形去水印](docs/default-precise-watermarks.md)。

默认正式流程先按图片内容识别原首图的各处引用，同步删除后独立回读，再启动 DeepSeek 审核。删除后须至少保留一张主图。见 [完整工作流](docs/current-workflow.md)。

# MyE-C Automation

0.2.21新增[历史原图只读重审](docs/snapshot-reaudit.md)，用当前提示词重审已封存、包括线上已删的原图；复用既有V2审核器，输出新Job，不自动恢复或写商品。

0.2.20修正[水印商品图的处理边界](docs/watermarked-product-images.md)：重复店铺水印和厂家原有边框不能直接触发整图删除；优先同原图替换或去字，无法安全处理时待复核。独立店铺商业宣传布局才适用宣传图整删规则。

0.2.19采用[图片内容由 DeepSeek 决定](docs/model-directed-images.md)：AI给出图片属性、最终动作及文字区域的保留／去字指令；程序负责固定业务规则与执行回读，不再按类别、文字归属或边框面积改写AI结论。历史回复和账本保留。

0.2.16新增[DeepSeek标题生成与图片流程合并](docs/deepseek-title-workflow.md)，规则仅参考独立 `title-rewriter/` 目录。启用 `allow_actions.TITLE_REWRITE` 后，原 `process` 命令同时处理英文标题；用 `fake --scenario twin --with-title` 可离线演示。

历史0.2.16完整隔离回归1060项及五个Fake流程通过；原Skill和开发源码在验证时不可访问。该版本交付时新标题功能尚未进行真实模型/线上写入验证；后续状态见[项目状态](docs/PROJECT_STATE.md)。

独立的 AliExpress 商品图片 V2 自动化软件，业务基准为 `68e168f1a08c6338cb0964dffbd021bb5e484556`。原 Skill 不参与安装或运行。

图片下载与回读使用[统一完整请求标识](docs/image-http-profile.md)。同时支持[已知保存成功的部分任务续办](docs/verified-partial-followup.md)、[SKU 图片按包装分别选择](docs/sku-image-selection.md)和[下载失败重试](docs/download-retries.md)。

### 图形界面

在项目目录运行 `.\run.cmd ui`。已安装的软件可运行 `myec-automation ui`。如果配置在其他目录，启动时加 `--config-dir "配置目录"`，也可在窗口中选择。

在「店铺」下拉框选择 shana1 或 62 店，输入商品 ID 或完整后台网址后点击「开始」。所选店铺使用各自的配置和任务目录，程序在后台会话核实店铺后处理商品。也可选择自定义配置目录。窗口默认选中「正式全流程」，每批确认一次。只查看审核结果时可切换为「只读审核」。

批量运行可一次粘贴完整商品清单，每行一个 ID 或网址，也可用逗号分隔。去重后按输入顺序分组，每批最多 5 件并行审核，同一账号的写入依次执行。当前批结束后自动启动下一批。遇到保存状态待确认或完整性错误时，流程保留当前批各任务的结果并列出尚未启动的商品。

上传地址支持后台地址末尾带斜杠。首次上传明确被拒绝、且尚未进入商品保存阶段的任务，可由受限续办接口建立新任务；保存结果未知时仍禁止盲重试。详见[上传失败与续办](docs/upload-recovery.md)。

已修复[明确店铺宣传图删除结论被程序错误降级](docs/explicit-poster-delete.md)的问题；模型原回复和历史账本保持原样。

支持[人工复核指定空白详情图的受限保存](docs/reviewed-blank-deletions.md)，不连带修改未授权图片，局部保存与整件验收分别记录。

现在支持[一条命令完整运行](docs/one-command.md)：

```powershell
.\run.cmd process https://39.107.244.239/products/5182
```

程序自行完成配置和密钥加载、下载重试、审核整改、SKU 选图、受限保存和新登录会话独立回读。商品授权由公共配置统一管理。`--audit-only` 仅审核。`--resume JOB_ID` 处理同一任务的中断恢复，保存结果未知时只执行回读核验。

当前交付范围、逐项验收和后续限制见 [交付状态](docs/DELIVERY_STATUS.md)。

0.2.15 提交前完整离线回归：1043 项通过，失败、错误、跳过和网络尝试均为 0。从实际 Git 暂存内容检出的四个 Fake 场景均通过；固定夹具按原始字节保留，避免跨平台换行转换破坏证据校验。这些结果不代表所有真实商品或生产环境均已验收。

当前本机按用户选择启用10图并发；软件支持1–10并发。保留低推理强度、下载限速/成功缓存和最终JSON展示，见 [运行设置](docs/runtime-tuning.md)。

Windows 开发目录可以直接使用：

```powershell
.\run.cmd configure init
.\run.cmd configure check
.\run.cmd doctor --config-dir .\local
.\run.cmd fake --scenario twin
```

初始化不会覆盖已有文件。账号请填写到本地 `local/site.local.json`，网关请填写到 `local/model.local.json`，密钥通过当前窗口的 `$env:VLM_API_KEY` 提供。检查不会登录后台或请求模型，缺少配置时退出 2 并列出缺项。具体操作见 [配置与准备说明](docs/configuration-and-readiness.md)。真实验证须按[独立提案](docs/real-validation-proposal.md)另行授权。

需要 Python 3.12+。在本目录安装：

```powershell
python -m venv .venv
.venv/Scripts/python -m pip install -e .
.venv/Scripts/python -m mye_c_automation --help
.venv/Scripts/python -m mye_c_automation doctor
.venv/Scripts/python -m mye_c_automation fake --scenario twin
```

安装后也可用 `myec-automation`。从任何工作目录运行均可。`fake` 使用程序生成图片、Mock DeepSeek、内存商品和独立 Fake reader；不会请求模型或访问线上商品。支持 `twin`、`frame`、`repair`、`keep`。输出一条 JSON，包含 Job ID、业务状态、Fake 保存/上传次数及报告位置。成功退出码 0，参数或配置错误 2；业务暂缓请检查 JSON 的 `status`，不能仅凭退出码认定整改完成。

默认开发数据在本项目 `data/`；wheel 安装后默认用户应用数据目录。可设置 `MYEC_DATA_ROOT` 或使用 Fake/status 的 `--data-root`。Job 自带预算账本、模型原始结果、内容 SHA 缓存、计划和独立回读证据；全局执行账本和上传节流在独立数据根下。新数据目录不导入旧授权、Job、账本或凭据。

```powershell
myec-automation status JOB_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
myec-automation workflow -- --help
```

`workflow` 委托唯一的既有工作流，提供读取、预演、受限执行和恢复接口；它仍要求明确站点配置、策略范围和执行授权。早期 5094 只读测试的授权和结果属于历史阶段；当前商品状态以对应任务报告为准。请勿将 Fake 通过理解为生产就绪。

完整离线回归（包含原发现集）还需可选兼容依赖和本地 TorchScript 测试依赖：

```powershell
.venv/Scripts/python -m pip install -e '.[lama,legacy-ocr]'
.venv/Scripts/python -B scripts/run_tests.py
```

Prompt、Schema 和配置随包安装在 `mye_c_automation/config`、`mye_c_automation/prompts`；`resources.resource_path()` 提供统一定位。配置示例不含密钥。编辑自己的配置副本，不改安装资源。LaMa 权重自行安装，参见 [模型配置](models/README.md)。开发模块地图见 [架构](reports/architecture.md)，完整验证和限制见 [验收报告](reports/migration-acceptance.md)。

Git 仅保留程序、文档及必要固定测试资源。`local/`、运行数据、模型权重、构建产物和现场运行报告留在本机；报告中的本机证据链接用于对应运行环境，克隆仓库后需自行运行测试生成。保留的迁移报告是历史阶段记录，当前版本与限制以本说明和 `docs/PROJECT_STATE.md` 为准。

只读保留的旧双模型验收兼容模块仅用于历史回归，不是当前 V2 策略。V2 仅 DeepSeek、置信度 RECORD_ONLY、未知 usage 为 null；正文商品图片纳入审核，正文文字/footer/样式及非图片字段保护。

文字水印模块新增单处、多处和大面积半透明文字处理，自动选择区域内字形样本并支持重叠分块 LaMa；原始模型结论与执行计划分开保留，仍须审核实际候选。[配置和能力说明](docs/general-text-watermarks.md)。
