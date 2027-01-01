# PhotoCheck · 契约 v4

五类记录是 A / B / C 三人共用的接口。**接口不定，三个人写出来的东西接不上**，所以这一层先行。

| 文件 | 作用 |
|---|---|
| `schema/photocheck-v4.schema.json` | 五类记录的严格定义（JSON Schema 2020-12），`additionalProperties: false` |
| `validate_records.py` | 校验器：结构 + 跨记录不变量 + 泄漏红线 |
| `migrate_v3.py` | v3 历史记录 → v4 的受限迁移 |
| `examples/valid_pipeline.json` | 一条完整闭环（1 张图 / 4 个 Finding / 3 条决定 / 1 份计划 / 1 份复检） |
| `tests/test_validate.py` | 39 条用例，纯标准库 |

## 五类记录

| 记录 | 谁产出 | 关键规则 |
|---|---|---|
| `ImageDescriptor` | B（K-01） | `width/height` 是方向矫正后的尺寸；坐标系固定 `top_left_pixels` |
| `Detection` | A（K-03/04/05/06/07） | 只读事实。`bbox` 在 `kind=meta` 时必须为 null；`evidence` 与 `kind` 固定对应 |
| `Decision` | C（K-11 界面） | 只有 `redact` / `retain`；**元数据不接受 Decision** |
| `RedactionPlan` | B（K-08） | 每个 redact 决定对应且只对应一个区域；手动补框 `finding_id=null`；二维码必须 `solid` |
| `VerificationReport` | B（K-09） | 必须绑定 `plan_revision`；`disposal_state` 由 checks 推出来，不能手写 |

## v4.1 文字发现扩展

旧记录沿用 `photocheck/v4`。同一图片可以包含 v4、v4.1、v4.2、v4.3 的 Detection，按每条记录的版本校验。以下十类使用 `photocheck/v4.1`。旧版程序需要先升级校验器才能读新类别。

| 子类 | 内容 |
|---|---|
| `contact_name`、`postal_address` | 姓名、地址或门牌 |
| `email`、`wechat`、`qq` | 邮箱、微信号、QQ 号 |
| `bank_card`、`otp`、`password` | 银行卡号、验证码、密码或口令。遮盖时必须为 `solid` |
| `tracking`、`barcode_text` | 快递单号、与已解码的一维条码对应的印刷文字 |

`details` 三个必填键为 `masked_preview`（固定为 `****`）、`needs_review`（布尔值）和 `basis`。
`basis` 限定为 `label`（标签）、`format`（格式）、`checksum`（校验位相符）、`barcode`（码下文字一致）或 `continuation`（地址续行）。禁止加入原文、后四位或自由描述。

一维码区域继续使用 v4 的 `qr_code`。`decodable=false` 表示仅有条纹形状依据，不能由此推断码值或用途。
决定、计划和复检报告继续使用 v4。应用交付报告的 `fields` 数组按项记录原图位置与选择，实际遮盖框见 `plan_regions`，写入像素时仍有额外边缘余量。

## v4.2 出行、证件与车辆

只有下表九类文字 Detection 使用 `photocheck/v4.2`。与 v4.1 共用三个受限详情字段。两个版本的子类集合互斥，禁止把版本标签改回旧值以兼容旧程序。图像描述、决定、计划与验证报告继续使用 v4。

| 子类 | 定位内容 | 遮盖方法 |
|---|---|---|
| `passenger_name` | 乘客姓名 | 按选择 |
| `ticket_number`、`travel_order`、`booking_ref` | 票号、出行订单号、订座编号 | 强制实心 |
| `passport`、`driver_license`、`student_id` | 护照号、驾驶证号、学号 | 强制实心 |
| `license_plate`、`room_number` | 车牌号、房间号 | 按选择 |

票据编号、证件号与码区可以分开选择，发现项不会保存可用于反查的原始内容。同一号码印在多个位置时，按位置分别处理。计划外的 v4.1、v4.2 或 v4.3 字段在交付时一律拦截。应用层展示和强制实心策略见 [field_policy.py](../photocheck/contract/field_policy.py)。

### 同页上下文与导出复检

v4.1 和 v4.2 沿用 `format` 表示上下文匹配。手机号附近的短中文姓名、有行政区和街道门牌依据的地址、同页独立重复的中文姓名或编号均标记 `needs_review=true`。重复姓名用 `contact_name`，不沿用患者或乘客身份。地址续行仍用 `continuation`，弱依据的续行继续待判断。v4.3 的重复编号沿用 `repeat`。匹配键只在处理当前图片时使用。

应用层 JSON 报告新增 `qr_text_candidates`，仅含原图坐标 `[x,y,w,h]` 数组。非空至少要求人工确认。`undecoded_qr` 中的区域仍拦截交付。两者均不改变 Detection 版本。

## v4.3 医疗、社保与保险单据

新版本只用于以下八种文字 Detection。其他记录和旧类别的版本不变。

| 子类 | 含义 | 选中后 |
|---|---|---|
| `patient_name`、`policyholder_name`、`insured_name` | 患者、投保人、被保险人姓名 | 按选择 |
| `medical_record`、`visit_number` | 病历号、就诊号 | 强制实心 |
| `social_security`、`health_insurance`、`policy_number` | 社保号、医保号、保单号 | 强制实心 |

`details` 仅含固定为 `****` 的 `masked_preview`、布尔值 `needs_review` 和枚举 `basis`。
带标签的记录使用 `label`。独立重复印刷的编号才允许使用 `repeat`，且必须设置
`needs_review=true`。同页匹配仅在一次检测的内存中进行，记录不含原值、尾号或可关联的指纹。

## 怎么用

```bash
# 单条 / 数组 / {"records": [...]} 都吃
python contract/validate_records.py record.json
python contract/validate_records.py contract/examples/valid_pipeline.json --json

# 作为库
from contract.validate_records import validate_records
report = validate_records(records)
report.raise_if_invalid()      # 不通过时抛 ContractError，里面带完整报告
```

装了 `jsonschema` 就走标准实现；没装就走本文件内置的等价实现（覆盖这份 schema 用到的全部关键字，**遇到不认识的关键字直接报错，不会静默放过**）。两条路径的测试都要求全绿。

## 校验分三层

**第一层 · 结构**：类型、枚举、必填、未知字段、`bbox` 尺寸、`detector_score` ∈ [0,1]、`masked_preview` 必须留 `*`。

**第二层 · 跨记录**（JSON Schema 表达不了的）：

| 错误码 | 含义 |
|---|---|
| `duplicate_image_descriptor` / `duplicate_detection_id` | 主键重复 |
| `ambiguous_finding_id` | 同一 `finding_id` 出现在多张图里，而 `Decision` 只带 `finding_id`，无法消歧 |
| `bbox_out_of_bounds` | 框超出工作图 |
| `decision_orphan` | 决定找不到对应 Detection |
| `decision_on_metadata` | 对元数据下决定（元数据整图自动清除） |
| `duplicate_decision_revision` | 同一 finding 的 revision 重复 |
| `redact_without_plan_item` | 决定要遮，但计划里没这块 |
| `plan_item_without_redact_decision` | 计划里有这块，但决定是 retain 或没有决定 |
| `qr_method_not_solid` | 二维码用了 blur / mosaic —— QR 有纠错，半遮可能仍可解 |
| `stale_verification` | `plan_revision` 与当前计划不一致，结论已失效 |
| `check_region_orphan` | 复检区域不在当前计划内 |
| `disposal_state_mismatch` | 四态与 checks 推导结果不符 |
| `residual_retained_orphan` | `reason=retained` 但没有对应的 retain 决定 |
| `failed_check_without_residual` | 区域 failed 却没写 residuals |

**第三层 · 泄漏红线**：递归扫描 `text_ref` / `payload_ref` / `raw_exif` / `payload` / `raw_*` / `thumbnail_*` 等字段名；手机号、身份证号的掩码预览里出现完整号码也判错。

## 改契约的规矩

1. 五类记录的字段增删**必须三人同意**，改的是 `schema/` 这份，不是各自的代码。
2. 加字段要同时补：schema、`tests/` 里一条正例一条反例、`docs/功能规格卡_v1.4.md` §0.2 的说明。
3. 跨记录规则写在 `validate_cross_record()` 里，每条都有独立的错误码，方便脚本判定。

## 两个还没定的口子

- **二维码 subtype 是否继续收缩**：属枚举变更，需三人同意（规格卡 §5 第 7 条同款）。
- **`Decision` 里没有 `image_id`**：规格卡 §0.2 规定 `Detection.id` 只在单个 `image_id` 内唯一。
  单图处理时没问题；批量数据里同一 id 落到两张图，决定就无法消歧。校验器按 warning 提示
  （不是错误——规格卡允许这种命名）。建议约定 id 里带 image_id，例如 `det-<image>-<kind>-<n>`。
