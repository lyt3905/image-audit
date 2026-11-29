# Space-Bunny 五张商品图的本地 LaMa 修复基线

![左侧为原图，中间按模型全部选区修复，右侧仅修确认的店名](overview.jpg)

模型对每张原图只请求一次，使用同一份[盲测提示词](prompt.txt)。本次修复使用[缓存坐标与逐图确认的编号](cases.json)，本地推理新增 0 个视觉模型 token。每个矩形在原始分辨率下向外扩 4 像素，用 LaMa 在带 32 像素上下文的局部区域修复，再将结果合成回选区。

| 样本 | 仅修确认店名的结果 |
|---|---|
| [金属配件](confirmed/metal.png) | 中央店名大部分消除，零件边缘变软，原字带下缘有细痕。 |
| [银色模型车](confirmed/silver.png) | 模型车下方的红色店名消除。 |
| [四款玩具拼图](confirmed/boxed.png) | 消除横幅右侧店名，保留库存文案及图中归属不明的淡字。 |
| [红色机器人](confirmed/red.png) | 保留型号及库存文案，店名所在深色横幅留有细横纹。 |
| [黄色机器人原图](../../../tests/测试图片素材/framed--3569febeac721325.webp) | 没有已确认的店名，确认版保持原图像素。 |

在项目 Python 环境安装 LaMa 可选依赖，并将匹配 [SHA-256 清单](../../../models/resources.json) 的 TorchScript 权重置于 `models/lama/big-lama.pt`。从仓库根目录运行：

```powershell
python scripts/v3_replay_space_bunny.py --output reports/space-bunny-replay --verify
```

使用新的输出目录。脚本逐图保存全部选区版 `all.png` 和确认版 `confirmed.png`。验证比较解码后的 RGB 像素与原始 CUDA 运行的摘要；不同推理设备或版本可能产生数值差异。
