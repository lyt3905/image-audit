> 0.2.34 起标题改写已加入默认流程。新建配置和当前活动本地策略默认 TITLE_REWRITE=true；明确设false仍可跳过。自动保存总开关不随之开启。下方“默认关闭”的说明属于旧版本。

# 商品流程中的 DeepSeek 标题修改

业务规则仅参考 `aliexpress-product-image-audit/title-rewriter/`。软件自带完整提示词，运行时不读取该目录。通过现有模型客户端、网关和 Job 账本调用 DeepSeek，不使用旧的本地固定词表生成器。

## 启用

在目标商品使用的 `automation.local.json` 中，将已有 `allow_actions` 对象的 `TITLE_REWRITE` 设为 `true`，保留其他动作和配置。支持商品专用配置 `local/products/商品ID/automation.local.json`。

可选策略配置：

```json
"title_rewrite": {"retries": 1, "retry_delay": 1, "confirmed_facts": []}
```

英文标题默认最多重试一次，同一 Job 恢复时也合计最多两次请求。`retries: 0` 可关闭重试，旧配置中的 2–5 按 1 执行。`retry_delay` 是重试前等待秒数，支持 0–30。标题和图片审核各用自己的重试设置。401/403 等明确的凭据错误不重试。标题使用现有 `model.local.json` 的 DeepSeek型号、网关、输出上限和推理强度，以及现有模型密钥。

旧配置继续兼容。示例策略默认关闭标题写入，初始化不会覆盖已有文件或扩大商品权限。启用后仍使用原有 `run.cmd process 商品链接`；`--audit-only` 只生成建议并报告。未知保存使用原有 `--resume JOB_ID` 回读，不重复生成或重发保存。

## 行为

- 店铺4使用 `In Stock`，店铺7使用 `Hot Sale`；完整前后缀、128字符上限、Megatank/Hasbro等规则与参考目录一致。
- 模型接收原始标题、现有英文标题、identityJson、SKU 名称或型号，以及按店铺 ID 加载的前缀、后缀和完整标题字数上限。模型直接生成带完整前后缀的标题，程序校验并保留原样返回。正文、图片、价格和后台凭据不进入请求。没有搜索或图片工具，不冒称已查证。
- 英文标题优先展示无横线编号，再用剩余字符逐项补带横线版本。保留完整词和编号，尽量用足 128 字符。单独的 `modelCode` 字段仍沿用现有格式。
- 保存前检查店铺前后缀、128 字符上限和商品信息。标题需保留可从商品资料确定的主型号、已识别的单一角色及明确的 `Upgrade Kit` 或 `Figure Set`。原标题明确是小比例、极小比例、极小迷你版或已写明 `Small Scale` 时保留 `Small Scale`。原标题缺少这类描述时省略。只有模板词的标题不会进入保存计划。
- 首次通过校验的结果即停止。格式或内容校验失败后，在现有重试次数内向模型反馈具体原因和必须保留的内容。warnings 仅记录和展示。最终失败时保留原题，图片整改继续。原始响应和失败原因随 Job 保存。
- 用户明确确认的套装等事实可填写到 `confirmed_facts`（最多10条，每条最多2000字符），单独发送并绑定到本次标题证据，不改写源商品资料或历史回复。
- 自动保存只更新 `titleEn`。`modelCode` 作为结果记录，不写型号/品牌，不调用中文回译。其他业务字段继续保护。
- 后台可能自动将正文首节点中明确标记 `shopTitle=true`、`generatedBy=INGEST_POST_PROCESS`、`generatedRole=SHOP_TITLE` 的标题文字由原英文题同步为新英文题。仅回读校验识别这一精确联动；发送正文、输入哈希和历史快照不改写，其他文字、样式和节点变化仍拒绝。
- 标题与图片/SKU整改合并进现有计划，正式整改阶段最多保存一次；七张主图预处理仍是此前独立阶段。
- `title.applied` 只有在保存收据及独立回读确认后才为true；GENERATED不代表已保存。用量缺失仍为null。

## 店铺专属翻译规则

通用规则在程序自带的 `title_rewrite.deepseek.md` 中。要补充某家店的规则，在运行配置目录（`automation.local.json` 同目录）创建 `title-prompts/<店铺ID>.md`。例如 Shop 7 使用 `title-prompts/7.md`，文件内容直接写该店的译名、措辞或优先级偏好。

程序只读取本次任务所属店铺的文件，拼到通用提示词后发出一次请求。文件缺失或只有空白时，沿用原有通用提示词。共用 JSON 协议和完整标题字数上限。若需调整该店前后缀，在同一文件夹创建 `title-prompts/<店铺ID>.json`，例如 `7.json` 填 `{"prefix":"Hot Sale","suffix":"Action Figures Collection Gifts"}`。只填需调整的字段即可，缺少的字段沿用默认值。模型按这些值生成完整标题，程序校验前后缀和长度。专属规则会增加本次请求的输入 Token。

实际发送的完整提示词保存在任务的 `title_generation.prompt.md` 中。任务校验会核对组合后的提示词和该任务记录，避免把不同版本的规则混在同一次任务里。

完整提示词：[title_rewrite.deepseek.md](../src/mye_c_automation/prompts/title_rewrite.deepseek.md)。原始响应及思考在Job的 `title_generation.json` 和模型账本；控制台只列最终标题、型号、警告和状态。

## 按店铺设置命令行标题输出

在 `automation.local.json` 同目录下创建 `title-output.local.json`。店铺 ID 使用 JSON 字符串，字段按数组顺序展示。以下是示例：

```json
{
  "4": ["titleEn"],
  "7": ["titleEn", "modelCode", "warnings"]
}
```

每个店铺的列表须包含 `titleEn`，也可包含 `modelCode` 和 `warnings`。文件不存在或当前店铺未配置时，`process` 沿用完整输出。标题生成失败时保留状态和原因。

此配置只整理 `process` 及其 `--resume` 的命令行 JSON 中的 `title` 字段。任务文件和报告保留完整结果。同一任务可在修改配置后通过 `--resume` 查看新格式，已完成任务直接读取已有结果。格式整理在本地完成，模型请求内容及次数保持一致。

## 站点中文回译恢复

站点回译只使用程序现有的 `translate-title` 接口。结果中的 `translation_response` 保留接口返回的 JSON，商品回读用于核对是否落库。接口超时、失败或缺少译文时，状态维持 `TRANSLATION_PENDING`，并记录错误。最多允许一次显式重试，重试前核对商品及任务状态。

离线演示 `run.cmd fake --scenario twin --with-title` 使用同一V2主流程、Mock DeepSeek、合并保存和独立回读，不访问真实模型或线上商品。
