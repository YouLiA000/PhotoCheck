# PhotoCheck 集成状态

更新时间：2026-12-26

## 2026-12-26 大图核验与批次恢复

- 基线为 `442a33e`。像素重建保留独立画布。PNG 和 JPEG 的差值检查按块累积全图直方图，
  手动实心框的内部检查按原规则计算 RGB 均值、RGB 第 99 百分位及透明度第 1 百分位。
  不裁掉额外边缘，不对原图降采样。自动发现项的内容探测、独立元数据回读与整图重扫保持开启。
- 每次交付仍核对图片和两份报告。ZIP 内的图片每次读取 256 KiB，核对实际写入的数据。
  全部通过后才发送响应头。失败时丢弃整包。`POST /api/batch` 对失效项返回
  从 0 开始的 `item_index`，按请求中的选中顺序计数。`recovery` 为 `regenerate`
  时保留编辑，为 `redetect` 时需用户确认清除旧记录并重做。前端核对检测与导出 ID，
  不用旧响应撤销新结果。普通写入错误不清空已选项。
- 用 Python 3.11 运行 `python -B tools/bench_photo.py`。脚本只在临时目录创建合成输入，
  每个场景预跑一次，再取三个独立进程的中位数。对照旧版时把同一脚本放进旧版的 `tools/`。
  4000×3000 RGBA PNG 使用一处 3800×2800 的黑色补框，计入载入、导出、区域和元数据核验，
  单独计时排除 OCR 和整图重扫。ZIP 使用三张独立的 3000×2600 RGB PNG，
  计入三组文件核对及打包，事后逐项核对顺序与摘要。峰值为工作进程的峰值驻留内存，
  不含浏览器、ExifTool 子进程或合成图构造开销。

## 2026-12-26 元数据对照与人工复核

- 本轮基于 #10 合入后的 `da6a9b1`。用合成图复现了 JPEG 备注随文件属性被过滤、
  仅含作者的图片被提示没有拍摄信息，以及等长文件保留修改时间后复用过期检查结果。
- `app/metadata_review.py` 将输入映射到固定类别。检测响应的 `source_metadata`
  提供展示项，`meta_count` 保持 v4 发现项计数。额外类别只作提示，不生成新的处置决定。
  页面人工查看进度只保存在当前图片的页面状态中。
- 应用报告的 `metadata.source`、`metadata.output` 和 `metadata.status` 区分原图发现、
  副本结果与核验状态。空数组表示完成检查且未检出，`null` 表示缺少记录。
  `verified` 要求最终验证器重新调用 ExifTool，检查技术白名单并核对当前副本摘要。
  只完成编码阶段的结构检查不能交付。原图或副本扫描失败时可能直接中止，不生成报告。
- 图片载入、导出及最终核验不复用或写入进程元数据缓存。独立读取接口按文件内容摘要复用结果。
  新增回归见 `app/tests/test_metadata_review.py`、`photocheck/tests/test_metadata_resolution.py`
  和 `app/tests/review.test.cjs`。内置自检与解压验收会比对元数据摘要。v4 契约、模型与依赖保持不变。

## 2026-12-26 单图与批量交付

- 基线为 #9 合入后的 `d656d7d`。本次把单图、ZIP、打开文件夹和临时记录清理放在同一阶段。
  应用在 `app/delivery.py` 集中判定交付条件，沿用 v4 区域判定。未更改检测模型和 v4 契约。
- 本地页面使用检测返回的 `image_url` 及处理返回的 `output_url` 和 `reports`。
  处理请求必须指定 `analysis_id` 和 `selected_ids`。原来的 `GET /api/output-image` 已停用。
  单图下载和打开文件夹分别使用 `POST /api/download` 与 `POST /api/reveal`。
  两者和 `POST /api/batch` 的每个 `items` 成员均提交 `analysis_id`、`export_id`、
  `revision`、`sha256`。需要人工核对时还要传布尔值 `confirmed: true`。
  该标志记录页面操作，不能证明用户实际看过图片。
- 更改方案后页面按结果标识撤销旧链接。清理时先撤销访问，再删除已知文件。
  部分失败时保留重试目标。请勿手动清空整个 `work/`，其中可能还有其他任务或用户另存的文件。
- 回归入口为 `python tools/smoke.py`。重点查看 `app/tests/test_delivery.py` 的本地 HTTP 测试、
  `test_adjacent_qr.py` 的双码组合和 `review.test.cjs` 的确认与清理流程。
  便携包仍通过 `python tools/build_app.py --verify-only` 验收。已发布的演示包未更新。

## 2026-12-25 交接

- 已发布的 [v1.0-demo](https://github.com/YouLiA000/PhotoCheck/releases/tag/v1.0-demo)
  仍是 11 月 22 日的便携包。[发布记录](R05发布记录_2026-11-22.md)列明了
  ZIP 的摘要和构建提交。历史测试数与断网证据只对应当时的环境和版本。
- `main` 已合入 #8 的 WebP、BMP 另存修复和 #7 的逐图复核、版本校验、
  手动补框、ZIP、报告字段限制与清理重试。相邻同类二维码的四种保留和遮盖
  组合已用合成码验证，ZIP 解码结果与选择一致。
- 当前交付检查从 `python tools/smoke.py` 开始。普通回归排除封存集。
  开发环境需 Python 3.11、团队依赖、ExifTool 13.61 及用于前端测试的 Node.js。
  `python tools/build_app.py --verify-only` 使用本机团队环境创建临时包，
  从含中文和空格的目录跑内置检查和实际下载，结束后移除临时包。
- 后续先对照 #7 合入后的行为，集中复核单图下载、批量导出、过期结果和
  本地清理的一致性。仅修复有复现证据的问题。正式发布前还需在干净工作树
  构建、用另一台机器确认离线运行并核对待发布资产。尚未发布新的版本。

## 2026-11-22 历史快照

以下为当日记录。

- 新仓库已建立为一个根提交 `fb1b572`，`main` 仅有该提交；
- A/B/C 代码已整合，后续加固在独立 PR 分支审核；
- 当前回归：按 `AGENTS.md` 四个测试组分别为 **102 / 240 / 381 / 43 passed**，
  合计 **766 passed**；仓库隐私扫描 **542 个文件通过**；
- 环境预检通过：Python 3.11.9、OpenCV contrib 4.10.0.84、ExifTool 13.61、Tesseract 5.5.3；
- K-07 本机授权样本 **22/20**，其中 22 张为单一人脸；两张多人脸照片单独隔离；
- R-04 双人人工判读已完成：芦文贵（C）与何易轩（A）各提交 30 行，
  两人一致率 100%、Cohen's kappa 1.0；
- K-14 源码扫描已覆盖 `app/`、`tools/` 等入口；验收机器的物理断网、
  外连/DNS 失败、离线冒烟和 Python/ExifTool 出站阻断证据已脱敏归档到
  `docs/evidence/20261121-224236/`，EX-01 已通过；
- 当前审计为 **42 PASS / 0 PARTIAL / 0 FAIL / 0 SKIP**；W4、W6、W8 均通过；
- A/C 已对 S-3、S-6、K-09、K-03、DR-003 和 DR-005 签字；K-03 正式判据已改为
  同机同次参考集比值。
- 本地 HTTP 服务已增加 Host、Origin 和 `Sec-Fetch-Site` 信任边界，
  阻止 DNS rebinding 与普通跨站请求；详见 `docs/信任边界加固_2026-11-22.md`。

## 2026-11-15 历史快照

## 当前结论

C 的 2026-11-08 全量包已经接入。B 当前仓库同时包含：

- `photocheck/`：A 检测器适配层与 B 的载入、处置、导出和复检运行时；
- `app/`：本地 Web 成品，入口为 `python app/main.py`；
- `dataset/`：43 张 dev、23 张已封存 lock、仅本地保留的授权真实照片；
- `eval/`：C 的 K-13 评测脚本；
- `ui/`：Gradio 5.50 最小界面；
- `contract/`：C 侧共享 v4 校验、掩码、风险与迁移工具。

契约已收敛为一份 Schema：`contract/schema/photocheck-v4.schema.json` 是唯一
权威，`photocheck/contract/schema/` 与 `app/vendor/photocheck/contract/schema/`
必须是其字节级镜像。运行时校验器已补上原始敏感字段、完整手机号 / 身份证号、
二维码 payload 摘要和未知字段扫描。C 的 38 份 dev 真值已全部通过 B 运行时校验。

## 已完成

- C 全量包 SHA-256：
  `AEB39A93E170BD25136555DB4285579593ECAA29FF0A0C407E3B5F57FD79618E`
- C 五套测试：223 passed。
- 本地 Web 应用测试：28 passed。
- `app/selfcheck.py`：三个检测器可用，ExifTool 13.61 可用，示例图端到端通过。
- 本地 Web API：健康检查通过，5 张内置示例可加载。
- 本地 Web 真实流程：`detect → Decision → 手动补框 → process_and_export`
  跑通；示例结果 `disposal_state=passed`、3 个区域检查、0 残留、0 计划外，
  导出图和 JSON/TXT 报告均已生成。
- lock 封存：49 个文件校验通过，记录哈希
  `bba15e422aa963eeec867c3aef666996bdf557151f9670d1a0a44752d57a03e1`。
- 新版 43 图 B 全链路：
  - 41 张可解析，2 张为预期无效 JPEG；
  - 32 张 `passed`；
  - 9 张 `not_applicable`；
  - 52 个区域复检；
  - `residuals=0`；
  - `unplanned_count=0`；
  - 检测器 warning 为 0。
- K-13 外部预测评测：
  - 38 张有真值的图；
  - 84 个对象，TP 84 / FN 0 / FP 0；
  - 召回 100%、精确 100%；
  - 掩码正确 42/42；
  - 仅代表当前 43 张合成 dev 集，不外推到实拍。
- 完整报告：
  `_c_full_20261108/integration-dev-full/integration-report.json`（本地验证产物）。
- C 进度审计：39 PASS / 1 SKIP（仅 Tesseract 未装，属于 R-04）；
  W4、W6、W8 闸门全部通过。
- `tools/smoke.py`：9/9 项通过。
- R-03 自动部分已完成：
  `docs/R03导出图复检_2026-11-08.md`；人工过度脱敏判读仍待完成。
- C 的 2026-11-13 便携包已核实：应用可启动，但原包夹带 `work/` 上传副本与
  处理产物、872 个 `.pyc`、内置解释器 `.pth` 报错，并缺少功能规格卡，不能原样发布。
- 高斯模糊从短边 1/4 提升到 3/4；demo-01、demo-03、demo-05 的模糊处置复检
  已由失败变为全部通过，复检机制保持不变。
- 我方便携构建已加入测试、vendor 同步、运行数据/缓存禁止、规格卡必需、
  内置自检和外部 SHA-256 等门禁。
- 我方便携成品：
  `dist/PhotoCheck_App_win64_20261114-185820.zip`；
  SHA-256 `E1CF5629CEB5291CFF70E31B0DEADC0508466732FCD08FADE7CCF77CDCB41B05`。
  独立解压后启动、健康检查、示例检测和模糊复检均通过。
- 浏览器层验收已完成：上传、取消决定、手动框、旧 revision 失效、
  `blur` 下二维码强制实心均通过。记录见
  `docs/浏览器层验收_2026-11-13.md`。
- 检测性能：原便携包首次选择示例 23.7 秒；修复后首次上传检测 4.0 秒。
  二维码 + 手动框处置 3.0 秒。Schema 编译缓存、真实尺寸预热和检测器串行化
  已接入。
- 已按 A 的 2026-11-13 检查报告修复：ExifTool 显式传入 ingest、包内 ExifTool
  自动发现、启动脚本设置环境变量、便携包携带 `msvcr120.dll`，自检不再把
  pyzbar 降级报成 OK。
- A 引擎已从 `4FC93DED` 升级到 `DD15E484`，BC-0013 单 block 重复号码已修复；
  A 测试 232 passed。
- A 报告核实与修复记录：
  `docs/A成品检查核实与修复_2026-11-14.md`。
- A 的 2026-11-15 交付已核实并整合：
  - ZIP SHA-256 `7A7206A6FC153D22E1D6F208890E4E32D16FEF14EE0EE6042D7E24CF5B95DDCE`；
  - 上游源码哈希 `1F1414B8...` 自校验 MATCH；
  - 第二层导出评测、第三层判读、K-03 AC 实测、R-04 双 OCR 和
    姓名/地址原型全部进入共享仓库；
  - B 只增加 detector warning 异常正文脱敏，集成后源码哈希为
    `87B1F7412A5B952FBCBEBC6E5C07122BC4494FA42073D5BB2241DD5A8FD59933`。
  记录见 `docs/A交付_v2_2026-11-15核实与整合_2026-11-15.md`。
- 已核实并修复 2026-11-14 外部审查的以下实现问题：
  - 单一 Schema 及双向示例互校；
  - 运行时隐私红线扫描；
  - 自检真实执行检测、处置、导出和复检；
  - 预热异常不再触发 `AttributeError`；
  - 新计划开始时旧输出与旧报告立即失效；
  - revision 改由服务端根据实际决定集合分配；
  - K-02 无 ExifTool 时使用 Pillow / 容器结构兜底；
  - 离线扫描覆盖 `app/`、`tools/` 等入口，并验证 guard canary；
  - 服务端错误响应和日志不再回传异常原文；
  - 24 小时清理本地上传与处置产物；
  - 失败案例索引路径改为仓库相对路径，README 补到 13 条。
- 审查中的技术栈差异已登记为
  `docs/decisions/DR-003-成品运行时技术栈追认_2026-11-14.md`，状态是**待 A/C
  书面确认**，不能当成已表决通过。
- Tesseract 5.5.3 已安装到 `D:\Program Files\Tesseract-OCR`，含
  `chi_sim/eng/osd`。
- R-04 第二 OCR 自动部分已完成：30 个已处理对象（20 手机号 / 10 身份证），
  同模型复检 30/30、Tesseract 30/30、交叉一致 30/30；原图正控 29/30。
  双人独立人工判读包已生成，但两位真实评审尚未填写，不能宣称 R-04 人工部分通过。
- B 的 K-03 / S-3 / S-6 / K-09 口径建议已写入
  `docs/B口径建议_K03_S3_S6_K09_2026-11-15.md`，等待 A、C 表决。
- A/C 已回报表决，三方技术口径已收敛到
  `docs/AC回B口径表决整合与最终方案_2026-11-15.md`：
  K-03 中位数 + p95 且固定 AC / 参考集；S-3 四个 subtype 均为 risk 3；
  S-6 采用 pass+非法生日丢弃、fail+任意生日保留的三态版；
  K-09 中 `not_run` / 缺 check / 检测器错误判 failed，`not_applicable` 判 pending。
  正式规格修订和代码同步尚未执行。
- C 的二次审查已核实并吸收到
  `docs/AC回B口径表决整合与最终方案_v2_最终意见_2026-11-15.md`。
  C 指出的三条 P0 均成立：旧 1686.3 ms 不是新参考集基线、p95 统计单位未定义、
  “缺 check”与“环境不可用”边界相撞；最终版已分别修正。
- C 回复声称 S-3/K-09/S-6 已修改并已出四份修订文本，但当前共享仓库中尚未
  发现这些文件或改动，因此只能确认其票面，不能计为已交付。
- K-03 / S-3 / S-6 / K-09 最终口径已落代码：
  - `qr_wechat_pay / qr_alipay / qr_wechat_group / qr_geo` 全部 risk 3；
  - K-09 `not_run / 缺 check / 检测器异常 -> failed`，
    `not_applicable -> pending`，手动区域只做结构检查并保持 pending；
  - S-6 三态和“丢弃候选占字符区间”四条回归已补；
  - 固定 OCR 参考集 `k03_ref_v1` 已生成、冻结并完成 AC 测量。
- R-03 第二、三层结果已合并到
  `reports/r03-layer23-20261115/summary.json`：
  最终导出文件 38/38 干净、残留 0、存活元数据 0；
  v1.4 五类范围人工判读 38/38 合适，过遮 0、欠遮 0。
  该结论明确不覆盖姓名、地址、邮箱，S-7 仍单列。
- 用户提供的 9 张授权人脸照片已完成去元数据、匿名 ID 和方向归一：
  人工真值 9，检测 7，正面/近正面 7/7；尚未达到 K-07 的 20 样本规模，
  报告见 `docs/K07人脸授权样本_2026-11-15.md`。
- 清理前已将旧构建、旧 ZIP、缓存、上传副本、中间 R-04 结果和临时 A 解压目录
  备份到项目内 `copy/cleanup_2026-11-15/`，该目录被 Git 忽略。

## 下一阶段

1. 审核 `release/v1.0-demo-20261122` 并合并；
2. 候选包 `PhotoCheck_App_win64_20261122-230252.zip`
   （SHA-256 `aaa67fa991b8737ecdf4562f8db3b55a732e7619236845c9ac84d0ca07f58cc0`）
   已完成独立解压自检，待审核后上传 Release；
3. 审核通过后创建 `v1.0-demo` tag；
4. 产品演示录像按用户决定延期，不阻塞当前候选包。

## 待决

- K-03 / S-3 / S-6 / K-09 已形成最终技术口径并落代码；A/C 已于 2026-11-22 签字。
- K-07 当前 9 个本地授权样本，不能宣称 20 样本总体验收完成。
- 成品使用标准库 HTTP 界面、ExifTool、opencv-contrib 和 3/4 模糊核，需按 DR-003
  追认或回退。
