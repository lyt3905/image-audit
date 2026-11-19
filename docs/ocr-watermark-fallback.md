# 去水印的OCR备选流程

OCR 备选默认启用。半透明文字校正或常规局部修复无法形成可执行掩膜、候选复核未通过时，可用本地 GPU OCR 编号，由 DeepSeek 选择编号，再按精细字形匹配从原图生成候选。

## 尝试顺序

先尝试适用的半透明文字校正及常规修复。首轮失败的图，有同商品的可靠样本时先尝试跨图字形匹配，再进入 OCR。依据复核给出的有效残字范围，最多补修一次。平滑小区域还可尝试 OpenCV Telea 和 Navier–Stokes。各方案按原图重新处理。OCR 固定三遍检测，每组最多八个样本，每样本三种留边。

OCR编号选择最多一次，沿用当前DeepSeek模型、配置和同一客户端/账本；备选候选生成后使用已有完整质量复核，再最多一次模型调用。模型分数仅记录，不作业务放行门槛。单处水印可使用一个已定位样本；重复组需要证明重复匹配。没有可靠字形时不会退回大矩形。

OCR只报告文字/位置，DeepSeek选择同组删除、保留、不确定编号及漏检内容；编号必须完整、唯一且来自实际检测。原V2审核目的、KEEP文字及保护标注保持。选择与此前明确命名的保护文字冲突时拒绝（例如已标为保留的JEZZY），不把“覆盖保护区的水印”和“保护文字本身”混为一谈。该字面一致性检查不代替模型语义判断；原始标注没有明确文本名称时仍须依靠初审语义与实际质量复核。

## 仍然执行的条件

流程仍会验证授权、图片 SHA、原始观察绑定、坐标、总掩膜上限、透明通道和掩膜外像素。保护区重叠按本地试修配置处理。OCR 候选失败后继续尝试其他符合条件的方案，最终只接受通过质量复核的候选。

OCR 检测、编号图、模型原始回复、选择结果、样本匹配证明和派生执行观察保存在对应尝试的 `ocr-fallback/` 目录。证据和执行哈希会在发布前核验。每次尝试的方案与结果记录于 `v2_quality.json`。

## 配置

使用原有image-options文件，在watermark_processing中设置：

```json
{
  "watermark_processing": {
    "ocr_fallback": true
  }
}
```

未填写时默认启用 OCR，设为 `false` 时跳过 OCR。外部重绘仍按既有显式配置和授权执行。

RapidOCR及其ONNX运行依赖已加入正常安装依赖，使用其随包模型，不依赖原Skill。已安装旧版的环境需重新安装/更新automation项目以补齐依赖。没有调用旧OCR语义分类器，没有修改既有视觉业务Schema。

## 验证范围

完整Fake主链覆盖首轮掩膜失败、实际质量失败、备选通过后上传保存及独立回读、第二轮失败零上传、两轮原图像素一致、首轮通过不启用OCR、显式关闭、授权拒绝及证据篡改。安装隔离测试禁止读取原Skill和开发源码。

当前本地验证另对五张冻结真实图运行新OCR和当前适配器，复用此前模型编号选择，未新增真实模型调用。三张候选与此前通过真实复核的候选字节一致，但不记为新的真实模型复核；另外两张明确待复核。具体统计与最终回归见reports/ocr-fallback-integration-report.md。


## GPU 运行环境

商品去水印的 OCR 备选要求检测、方向分类和识别三个阶段启用 GPU。
ONNX Runtime 优先选择 CUDA，Windows 可使用 DirectML。
没有 GPU provider、引擎初始化失败或执行出错时，该图片留待复核。

Windows 可在项目虚拟环境完成安装后启用 DirectML：

```powershell
.venv/Scripts/python.exe -m pip install --no-deps onnxruntime-directml
.venv/Scripts/python.exe -c "from onnxruntime import get_available_providers; print(get_available_providers())"
```

RapidOCR 的依赖声明会安装 CPU 版 ONNX Runtime。两种发行包共享同一模块路径。
若之后更新依赖导致 DirectML provider 消失，在该虚拟环境重新安装 DirectML 版。
实际使用的 provider 会写入 OCR 备选证据。
