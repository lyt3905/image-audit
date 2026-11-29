> 网页和定时审核共用默认规则。主图超过 6 张可继续审核，审核不会自动删除图片。旧任务的写入结果仍须回读核对。见 [当前工作流](current-workflow.md)。

# 输入商品链接，程序自行运行

0.2.16起，可按[标题配置](deepseek-title-workflow.md)启用DeepSeek标题生成。已批准标题与图片整改合并保存并独立回读；标题警告/失败时保留原题，图片流程继续。

在 automation 目录运行：

```powershell
.\run.cmd process https://39.107.244.239/products/5182
```

安装包使用 `myec-automation process https://39.107.244.239/products/5182`。

配置完成后，只需要这一条命令。程序自行读取配置和密钥、核对店铺，然后下载商品图片并调用 DeepSeek。此后按审核结果匹配同照片干净版本、去水印及检查质量、分别选择 SKU 图片、预演、上传保存，并用新登录会话独立回读。证据不足的项目保留并列入报告。当前入口为命令行。

正式流程中，整件商品审核完成、没有待复核项且独立回读通过时，程序会将管理系统中的待编辑商品（`PENDING`）推进到待生图（`EDITING`），并再次回读确认。单件、批量和 GUI 共用此规则。只读审核和部分整改完成的商品维持原状态。

## 配置一次

默认开发目录 local；独立安装后为用户应用配置目录。`--config-dir` 或 `MYEC_CONFIG_DIR` 可指定，不依赖命令的工作目录。

| 文件 | 内容 |
| --- | --- |
| site.local.json | 后台 base、账号 user、密码 pwd；商品链接必须属于该后台 |
| model.local.json | DeepSeek 网关、输出上限、推理强度和审核并发 |
| model-key.local.json | `{"VLM_API_KEY":"本地填写密钥"}`；已有环境变量优先 |
| automation.local.json | enabled、店铺/商品范围、动作开关和每任务限制 |
| image-options.local.json | 图片修改权利、掩膜上限和独立 LaMa 权重 |
| download.local.json | 下载间隔、重试次数和退避时间 |

单件和批量共用配置目录中的 `automation.local.json` 和 `image-options.local.json`。正式执行的商品范围由公共配置中的店铺和商品授权决定。新配置每批默认最多 5 件。权重相对路径以公共图片配置文件所在目录为基准。

密钥只临时提供给本次运行，结束后还原环境。标准输出只有最终结果 JSON；运行提示写到标准错误和 process_events.jsonl。原始回复、思考和账本保存在 Job，不会打印密钥。

## 只审核与恢复

```powershell
.\run.cmd process https://39.107.244.239/products/5182 --audit-only
.\run.cmd process https://39.107.244.239/products/5182 --resume JOB_实际任务ID
```

只读模式跳过首图预删除、上传和保存。恢复必须匹配原链接、模式、策略和商品配置。已完成任务直接返回原结果。首图预处理阶段遇到保存结果不明时，使用该阶段的 Job ID 恢复。程序先回读确认原保存结果，再创建正式审核任务。恢复过程保留原阶段证据，避免重复删除和保存。

对于保存已确定成功、仅部分图片未能读取的任务，程序独立核对旧写入范围与当前状态，再通过既有受限续办机制建立新任务。旧 Job 和账本保留。新版本登记任务位置；非常早期旧任务若没有登记、也不在当前 jobs 下，会报告 PREVIOUS_JOB_EVIDENCE_REQUIRED，不猜测位置或重置账本。

`--shop 7` 可固定店铺；不填时读取当前登录店铺并按策略核对，不切换店铺。`--data-root` 指定运行数据目录。

## 结果

最终 JSON 给出 Job ID、报告路径、上传/保存次数、模型调用和已知用量、待复核项及独立核验结果。

| 状态 | 含义 |
| --- | --- |
| AUTO_VERIFIED | 本任务完成、独立回读通过，无待复核项 |
| PARTIALLY_AUTO_FIXED | 已执行可确定整改，仍有待复核项 |
| REVIEW_REQUIRED | 未读图片、核验失败或其他待复核情况；查看 technical_status 和报告 |
| APPLY_UNKNOWN | 保存结果未确定，只能回读恢复 |
| STATUS_TRANSITION_UNVERIFIED | 审核已完成，待生图状态尚未确认。已发起状态更新时，使用原 Job ID 恢复只会回读确认 |
| AUDITED | 只读审核运行结束，不代表已经整改 |
| FAILED / ERROR | 运行或配置失败 |

退出 0 表示得到明确结果，仍需看状态；2 为配置/运行错误；3 为未知写入、占用或尚未完成的写入阶段。`whole_product_clean=false` 时不能声称整件完成。主图预处理与正式审核分别最多保存一次，因此触发七图规则时可有两个保存阶段。

本轮开发使用离线 Fake/Mock 验证，不为演示新入口再次调用 5182 真实模型或修改线上商品。新入口的生产验收与该商品原有待复核项分别记录。

## 定时自动审核

Windows 任务每天北京时间 09:30 至 21:00 每半小时启动 `run.cmd scheduled-audit`。批处理使用仓库的 `local` 配置和 `data` 目录，商品扫描、审核、回写和状态推进由它启动的程序执行。先运行 `run.cmd scheduled-audit --baseline-only`，读取现有待编辑商品作为基线。再在 PowerShell 中运行 `scripts\Register-ScheduledAudit.ps1`，将 `ImageAudit-ScheduledReview` 注册到 Windows 任务计划程序。上一轮仍在运行时跳过本次。运行时需要 Windows 已登录当前用户，锁屏时也可运行。

后续扫描当前已授权店铺的全部待编辑商品，只处理基线之后首次发现的商品。每轮按配置限制处理件数。开启首图预处理后，定时入口先按内容移除原首图及相同引用，至少保留一张不同的主图，并在回读确认后开始审核。定时任务重试或重新审核同一商品时会保留首图预处理记录。修复图仍须通过复核和回读；全部通过后才推进到待生图，有未决项时继续留在待编辑。

定时审核按每个 SKU 规格实际挂载的图片判断是否通过。发现有盒／无盒图不匹配时，启用 SKU 调整的店铺可复用同一套选图流程，用已通过审核、包装匹配的商品原图替换错挂的规格图。规格缺图、图片未通过或缺少合格替代图时记为待复核。商品级 SKU 图集为空时，实际规格图仍可独立通过审核。

网页和定时审核默认关闭整图删除。模型建议删除的商品图会保留并列入复核。厂家宣传图上的型号、功能和配件说明按产品内容保留。

定时审核按 `TITLE_REWRITE` 配置执行英文标题改写。校验通过的新标题与已通过的图片整改一起保存并回读核验。标题生成失败时保留原题，已通过的图片整改仍可保存。

单件审核错误或已确认保存但需要内容复核时，记录问题并继续审核其他商品。商品保存或状态更新结果不明确时，暂停本批后续写入。恢复时使用原 Job 回读核对。店铺、账号或审核策略变更以及全局完整性错误也会暂停批次。

账本保存在数据目录的 `ledger/scheduled-image-audit.json`，每轮结果在 `logs/scheduled-image-audit-*.json`。如果保存结果不明确，下一轮优先用原 Job 回读确认，避免重复提交。已明确完成的部分整改不会在每次轮询时重新审核。

每轮结束后更新 `reports/scheduled-review.md`，记录待复核商品、原因和对应的审核报告。浏览器可打开 `reports/scheduled-review.html`，查看原图、DeepSeek 审核意见及去水印候选图的并排对照。可运行 `run.cmd scheduled-audit --review-report-only` 根据本地账本重建清单。

## 62 店本地审核

62 店的后台 ID 为 `4`。本地配置目录为 `local/shops/4/`，执行策略的店铺白名单为 `[4]`。任务、账本、日志和待复核图文清单写入 `data/shops/4/`。

在管理系统选中 62 店后，通过以下命令登记已有待编辑商品。此步骤只读取后台数据。

```cmd
run.cmd scheduled-audit --baseline-only --config-dir local\shops\4 --data-root data\shops\4
```

运行 `scripts\Run-Shop62Audit.cmd` 审核基线之后发现的新增待编辑商品。需要复跑已有待编辑商品时，可重复传入 `--product-id 商品ID` 指定范围。只读试跑用 `run.cmd process 商品链接 --shop 4 --audit-only --config-dir local\shops\4 --data-root data\shops\4`。待复核图文清单位于 `data/shops/4/reports/scheduled-review.html`。
