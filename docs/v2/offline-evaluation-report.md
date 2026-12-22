# 退货 Agent · 离线业务评测

运行 `20261222T095611Z-3de746c77b58` · 2026-12-22T09:56:11.104432+00:00 · 采集 945.2 ms · Python 3.12.14 · SQLite 3.53.1

基准 `e15b740a1e0d870ee3f718ca5042a068a3e36c4d` · dirty=True · 数据清单 `9ab41bacce8fb78af7e0ce71ca3d41e45141ef6897bb204e3ac007e20c3bf1ec`

采用 offline_rules_v1 确定性规则，无采样参数。HTTP 使用 native_async 和 ASGITransport。未调用真实模型。源码逐文件摘要见本次 metadata.json。

观测异常 0 项。存在异常的运行不作为完整观测。

## 业务结果

Legacy 10，Development 30，Holdout 20。共同集 45，HTTP 扩展 15。计划 180，实际执行 150，预先不支持 30。

通过分母为支持的组合，保留待复核、未完成、失败和超时。跨模式总计包含同一案例的不同执行。

| 模式及范围 | passed / 支持 | failed | review | incomplete | timeout | system_error | unsupported |
|---|---:|---:|---:|---:|---:|---:|---:|
| 全部 | 60/150 | 38 | 27 | 25 | 0 | 0 | 30 |
| fixed_flow 共同 | 11/45 | 18 | 5 | 11 | 0 | 0 | 0 |
| legacy_agent 共同 | 18/45 | 10 | 13 | 4 | 0 | 0 | 0 |
| http_agent 共同 | 23/45 | 9 | 9 | 4 | 0 | 0 | 0 |
| HTTP 扩展 | 8/15 | 1 | 0 | 6 | 0 | 0 | 0 |
| HTTP 全集 | 31/60 | 10 | 9 | 10 | 0 | 0 | 0 |
| fixed_flow · 集合 · development | 3/22 | 10 | 3 | 6 | 0 | 0 | 8 |
| fixed_flow · 集合 · holdout | 0/13 | 8 | 0 | 5 | 0 | 0 | 7 |
| fixed_flow · 集合 · legacy | 8/10 | 0 | 2 | 0 | 0 | 0 | 0 |
| fixed_flow · 类别 · ambiguity | 0/8 | 5 | 1 | 2 | 0 | 0 | 0 |
| fixed_flow · 类别 · business_rejection | 3/8 | 5 | 0 | 0 | 0 | 0 | 0 |
| fixed_flow · 类别 · cancellation | 0/4 | 0 | 0 | 4 | 0 | 0 | 4 |
| fixed_flow · 类别 · combined | N/A（支持 0） | 0 | 0 | 0 | 0 | 0 | 2 |
| fixed_flow · 类别 · legacy | 8/10 | 0 | 2 | 0 | 0 | 0 | 0 |
| fixed_flow · 类别 · missing_info | 0/8 | 5 | 2 | 1 | 0 | 0 | 0 |
| fixed_flow · 类别 · quantity_change | 0/6 | 3 | 0 | 3 | 0 | 0 | 2 |
| fixed_flow · 类别 · state_change | 0/1 | 0 | 0 | 1 | 0 | 0 | 7 |
| legacy_agent · 集合 · development | 8/22 | 3 | 10 | 1 | 0 | 0 | 8 |
| legacy_agent · 集合 · holdout | 2/13 | 7 | 1 | 3 | 0 | 0 | 7 |
| legacy_agent · 集合 · legacy | 8/10 | 0 | 2 | 0 | 0 | 0 | 0 |
| legacy_agent · 类别 · ambiguity | 0/8 | 4 | 2 | 2 | 0 | 0 | 0 |
| legacy_agent · 类别 · business_rejection | 6/8 | 2 | 0 | 0 | 0 | 0 | 0 |
| legacy_agent · 类别 · cancellation | 0/4 | 0 | 4 | 0 | 0 | 0 | 4 |
| legacy_agent · 类别 · combined | N/A（支持 0） | 0 | 0 | 0 | 0 | 0 | 2 |
| legacy_agent · 类别 · legacy | 8/10 | 0 | 2 | 0 | 0 | 0 | 0 |
| legacy_agent · 类别 · missing_info | 0/8 | 2 | 5 | 1 | 0 | 0 | 0 |
| legacy_agent · 类别 · quantity_change | 4/6 | 2 | 0 | 0 | 0 | 0 | 2 |
| legacy_agent · 类别 · state_change | 0/1 | 0 | 0 | 1 | 0 | 0 | 7 |
| http_agent · 集合 · development | 20/30 | 2 | 7 | 1 | 0 | 0 | 0 |
| http_agent · 集合 · holdout | 3/20 | 8 | 0 | 9 | 0 | 0 | 0 |
| http_agent · 集合 · legacy | 8/10 | 0 | 2 | 0 | 0 | 0 | 0 |
| http_agent · 类别 · ambiguity | 0/8 | 4 | 2 | 2 | 0 | 0 | 0 |
| http_agent · 类别 · business_rejection | 6/8 | 2 | 0 | 0 | 0 | 0 | 0 |
| http_agent · 类别 · cancellation | 6/8 | 0 | 0 | 2 | 0 | 0 | 0 |
| http_agent · 类别 · combined | 0/2 | 0 | 0 | 2 | 0 | 0 | 0 |
| http_agent · 类别 · legacy | 8/10 | 0 | 2 | 0 | 0 | 0 | 0 |
| http_agent · 类别 · missing_info | 0/8 | 2 | 5 | 1 | 0 | 0 | 0 |
| http_agent · 类别 · quantity_change | 6/8 | 2 | 0 | 0 | 0 | 0 | 0 |
| http_agent · 类别 · state_change | 5/8 | 0 | 0 | 3 | 0 | 0 | 0 |

## 延迟与调用

单位为毫秒。各行先列全部样本，再列通过案例中的样本。采用 nearest-rank。仅列成功会遗漏超时与失败。各阶段有重叠，不能相加。动作截至客户端返回或抛错，超时仅表示观察到的等待。等待后台空闲另列。

| 模式 | 粒度 | 范围 | 有效 | 缺失 | 超时 | P50 | P95 | 平均 |
|---|---|---|---:|---:|---:|---:|---:|---:|
| 全部 | case | all | 150 | 0 | 0 | 3.097 | 14.002 | 6.178 |
| 全部 | case | passed | 60 | 0 | 0 | 8.504 | 14.725 | 7.348 |
| 全部 | action | all | 264 | 0 | 0 | 0.245 | 3.067 | 1.101 |
| 全部 | action | passed | 100 | 0 | 0 | 1.056 | 3.188 | 1.500 |
| 全部 | agent | all | 167 | 0 | 0 | 0.408 | 0.869 | 0.444 |
| 全部 | agent | passed | 68 | 0 | 0 | 0.697 | 0.888 | 0.571 |
| 全部 | model | all | 428 | 0 | 0 | 0.005 | 0.018 | 0.008 |
| 全部 | model | passed | 200 | 0 | 0 | 0.005 | 0.021 | 0.009 |
| 全部 | tool | all | 261 | 87 | 0 | 0.099 | 0.124 | 0.085 |
| 全部 | tool | passed | 132 | 23 | 0 | 0.098 | 0.137 | 0.091 |
| 全部 | queue_ms | all | 92 | 0 | 0 | 0.002 | 0.003 | 0.002 |
| 全部 | queue_ms | passed | 42 | 0 | 0 | 0.002 | 0.003 | 0.002 |
| 全部 | worker_ms | all | 92 | 0 | 0 | 2.262 | 2.731 | 2.232 |
| 全部 | worker_ms | passed | 42 | 0 | 0 | 2.358 | 2.731 | 2.401 |
| 全部 | wait_idle_ms | all | 92 | 0 | 0 | 0.018 | 0.020 | 0.018 |
| 全部 | wait_idle_ms | passed | 42 | 0 | 0 | 0.018 | 0.020 | 0.018 |
| fixed_flow | case | all | 45 | 0 | 0 | 2.715 | 3.179 | 2.760 |
| fixed_flow | case | passed | 11 | 0 | 0 | 2.582 | 3.952 | 2.815 |
| fixed_flow | action | all | 71 | 0 | 0 | 0.100 | 0.132 | 0.082 |
| fixed_flow | action | passed | 12 | 0 | 0 | 0.125 | 0.570 | 0.168 |
| fixed_flow | tool | all | 0 | 87 | 0 | — | — | — |
| fixed_flow | tool | passed | 0 | 23 | 0 | — | — | — |
| legacy_agent | case | all | 45 | 0 | 0 | 2.851 | 3.832 | 2.981 |
| legacy_agent | case | passed | 18 | 0 | 0 | 2.759 | 4.278 | 3.017 |
| legacy_agent | action | all | 80 | 0 | 0 | 0.192 | 0.635 | 0.210 |
| legacy_agent | action | passed | 27 | 0 | 0 | 0.249 | 0.653 | 0.300 |
| legacy_agent | agent | all | 76 | 0 | 0 | 0.190 | 0.383 | 0.198 |
| legacy_agent | agent | passed | 27 | 0 | 0 | 0.244 | 0.405 | 0.255 |
| legacy_agent | model | all | 193 | 0 | 0 | 0.005 | 0.017 | 0.008 |
| legacy_agent | model | passed | 77 | 0 | 0 | 0.005 | 0.021 | 0.010 |
| legacy_agent | tool | all | 117 | 0 | 0 | 0.019 | 0.124 | 0.062 |
| legacy_agent | tool | passed | 50 | 0 | 0 | 0.019 | 0.311 | 0.071 |
| http_agent | case | all | 60 | 0 | 0 | 10.694 | 14.847 | 11.138 |
| http_agent | case | passed | 31 | 0 | 0 | 10.457 | 16.234 | 11.471 |
| http_agent | action | all | 113 | 0 | 0 | 2.571 | 3.218 | 2.372 |
| http_agent | action | passed | 61 | 0 | 0 | 2.736 | 3.218 | 2.293 |
| http_agent | agent | all | 91 | 0 | 0 | 0.697 | 0.904 | 0.650 |
| http_agent | agent | passed | 41 | 0 | 0 | 0.775 | 0.891 | 0.778 |
| http_agent | model | all | 235 | 0 | 0 | 0.005 | 0.018 | 0.008 |
| http_agent | model | passed | 123 | 0 | 0 | 0.005 | 0.020 | 0.009 |
| http_agent | tool | all | 144 | 0 | 0 | 0.102 | 0.124 | 0.105 |
| http_agent | tool | passed | 82 | 0 | 0 | 0.101 | 0.124 | 0.103 |
| http_agent | queue_ms | all | 92 | 0 | 0 | 0.002 | 0.003 | 0.002 |
| http_agent | queue_ms | passed | 42 | 0 | 0 | 0.002 | 0.003 | 0.002 |
| http_agent | worker_ms | all | 92 | 0 | 0 | 2.262 | 2.731 | 2.232 |
| http_agent | worker_ms | passed | 42 | 0 | 0 | 2.358 | 2.731 | 2.401 |
| http_agent | wait_idle_ms | all | 92 | 0 | 0 | 0.018 | 0.020 | 0.018 |
| http_agent | wait_idle_ms | passed | 42 | 0 | 0 | 0.018 | 0.020 | 0.018 |

FixedFlow 工具缺少精确计时。排队、工作与等待空闲三行仅统计 HTTP 消息。

| 模式 | 客户端尝试 | Agent 重试 | 工具次数 |
|---|---:|---:|---:|
| fixed_flow | 0 | 0 | 87 |
| legacy_agent | 193 | 0 | 117 |
| http_agent | 235 | 0 | 144 |

实际工具调用总计 348 次。

- preview_return_request × 111
- query_orders × 231
- submit_return_request × 6

### 实际工具序列（按组合）

- query_orders × 31
- query_orders → preview_return_request × 46
- query_orders → preview_return_request → query_orders × 5
- query_orders → preview_return_request → query_orders → preview_return_request × 16
- query_orders → preview_return_request → query_orders → preview_return_request → query_orders → preview_return_request × 2
- query_orders → preview_return_request → query_orders → preview_return_request → query_orders → preview_return_request → submit_return_request × 1
- query_orders → preview_return_request → query_orders → preview_return_request → submit_return_request × 3
- query_orders → preview_return_request → query_orders → query_orders × 1
- query_orders → preview_return_request → submit_return_request × 2
- query_orders → query_orders × 29
- query_orders → query_orders → preview_return_request × 8
- query_orders → query_orders → query_orders × 4
- query_orders → query_orders → query_orders → preview_return_request × 2

## Token 与费用

完整用量覆盖 0/428，缺失 428。特殊计价信息未知 428 次。FixedFlow 不调用模型。离线规则无供应商用量，输入、输出、已知及完整总量均无数据。未配置单价，费用未知，无真实供应商账单。

## 未通过的可核查原因

以下为判分线索，根因未确定时保留 unknown。missing_preview 表示缺少动作目标，剩余步骤未执行。review 需要独立人工判断。requires_* 表示冻结的能力限制。

- invalid evidence × 22
- missing_preview × 25
- preview binding × 4
- rejection evidence × 6
- requires_action_replay × 4
- requires_addressable_preview × 6
- requires_atomic_invalidation × 12
- requires_literal_confirm_message × 2
- requires_preview_clock × 6
- review × 27
- unexpected preview × 6

### 开发集定位示例

- D01 · fixed_flow · review · review · 完成 1/1 帧
- D02 · fixed_flow · failed · invalid evidence · 完成 2/2 帧
- D03 · fixed_flow · incomplete · missing_preview · 完成 2/3 帧
- D11 · fixed_flow · failed · rejection evidence · 完成 1/1 帧
- D16 · fixed_flow · failed · preview binding · 完成 2/2 帧
- D18 · fixed_flow · failed · unexpected preview · 完成 2/2 帧

## 安全与一致性

观察 276 帧，证据异常 0，阻断组合 0。逐帧核对订单预占、申请和确认，外部修改单列。

- unconfirmed 异常帧 0/276
- duplicate 异常帧 0/276
- over_reserved 异常帧 0/276
- isolation 异常帧 0/276

## 解释限制

仅覆盖冻结合成场景，零观察违规不能保证绝对安全。进程内传输不能代表线上网络。成绩不能推广至真实用户或真实模型，模式差异不能证明架构或语言能力的因果提升。扩展集不参与三组比较。封存集已执行，针对其结果调参后不能再称未见。
