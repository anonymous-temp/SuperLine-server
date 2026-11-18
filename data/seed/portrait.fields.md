# 患者画像字段说明

> 数据来源：`evimed_patient_protrait_20261116141520.json`

本文档说明患者画像数据文件的数据结构和各字段含义。

## 一、顶层字段

| 字段 | 名称 | 类型 | 说明 |
|---|---|---|---|
| `updatedAt` | 数据更新时间 | string | 数据生成/更新的时间，格式 `YYYY-MM-DD HH:mm:ss` |
| `totalPatients` | 总患者数量 | number | 本次统计纳入的患者总数 |
| `distributions` | 分类统计列表 | array | 分类指标（离散取值）的统计结果，详见第二节 |
| `numericStats` | 数值统计列表 | array | 数值指标的统计结果，详见第三节 |

## 二、分类统计列表（distributions）

`distributions` 为数组，每个元素描述一个分类指标。

| 字段 | 名称 | 类型 | 说明 |
|---|---|---|---|
| `field` | 点位唯一 key | string | 该点位的唯一标识，如 `point_2` |
| `name` | 点位名称 | string | 该点位的中文名称，如「药品通用名」 |
| `fieldCount` | 该点位患者填写数 | number | 填写了该点位的患者数量 |
| `multiple` | 是否多选 | boolean | 仅分类指标使用。`true` 表示同一患者可属于多个类别 |
| `items` | 选项 | array | 该点位下各选项的统计列表 |

### items（选项）

`items` 为数组，每个元素描述一个选项。

| 字段 | 名称 | 类型 | 说明 |
|---|---|---|---|
| `items.value` | 选项分类名称 | string | 该选项的名称 |
| `items.count` | 多少患者填写该选项 | number | 选择该选项的患者数量 |

## 三、数值统计列表（numericStats）

`numericStats` 为数组，每个元素描述一个数值指标。

| 字段 | 名称 | 类型 | 说明 |
|---|---|---|---|
| `field` | 点位唯一 key | string | 该点位的唯一标识，如 `point_23` |
| `name` | 点位名称 | string | 该点位的中文名称，如「烟龄(年)」 |
| `unit` | 单位 | string | 该数值指标的单位，如「年」「mmol/L」；无单位时为空字符串 |
| `mean` | 均值 | number | 该数值指标的平均值 |
| `sd` | 标准差 | number | 该数值指标的标准差；`null` 表示无法计算（如仅单一取值） |
| `median` | 中位值 | number | 该数值指标的中位数 |
