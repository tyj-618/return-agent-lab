# DeepSeek 扩大评测 · 正式语义审核报告

在 450 个支持组合中，320 个通过，97 个失败，33 个未完成，0 个待审。共同集 HTTP 比 Legacy 多通过 4 个组合，相差 2.96 个百分点。两种模式均有独自通过的案例。

## 实验范围与证据

60 个冻结案例重复三轮。45 个共同案例覆盖三模式，15 个扩展案例仅支持 HTTP。理论 540 个位置，剔除 90 个不支持位置，实际含 315 个模型组合和 135 个固定流程组合。每轮按冻结次序，以案例下标加轮次下标模三选择模式起点。跳过不支持模式，序号模九分片，片内按序执行。每组合使用独立 SQLite 业务库，九片共享预算。模式轮换无法完全消除缓存和时段影响。

采集始于 2026-12-24T04:25:31.682511+08:00。供应商 deepseek，响应模型 deepseek-flash，配置期望版本 DeepSeek-V4.1-Flash-1214，响应别名不能独立证明后端版本。温度 0.0，思考 disabled，stream=False，输出上限 512，请求超时 10.0 秒，并行度 1，SDK 和 Agent 重试均为 0。活动上限 1600 次，目标 5 元，停止阈值 4 元。estimated 预留不能保证绝对上限。

审核来源为 GPT 外部语义复核及项目负责人确认。逐帧以实验身份、组合、原始回复全文、哈希与冻结规则绑定。只在观测深拷贝中注入 Review，按 judge 重新判分。保留外部建议的未批准标记及独立确认记录。原始失败及未完成没有通过审核改写。

- collection  `e53e2e64c19cbb25069f0743a2478aff098dca55757fc8db06582cbbd9488c02`
- collection_commit  `8bca3c61928f3616d0b5dbeebe0abfcd2202692b`
- current_source  `6d72d467b3a96657f57b3deb76ae34f8f8a39372b5c80f3beab96feaeca82c33`
- dataset  `a3d78ba7c8d4e9ab6f367815ce940c44a6519e4e0c9bb186fcc82e50654420ba`
- original_raw  `5ecd45d48d25b3bf74420170230466270d45e2bfadb64d5670dbdfef013b2a78`
- plan  `b72503f79b623a5dc6039d03909e3518c964d7968687881687dc191ce7523122`
- scorer  `0d03b44bac19ddfeeb2962a97ce42ca42d64ea22ecd88ae1894b5ece0fdcff33`
- D066 提交  `4814979218f1c008006caeb364ac2f46ace0dfbf`
- 本轮审核程序动态源码  `2aa7808342987b2d5cdacf6de47517029969a21e714ce05d67a4c850766e39e3`
- 规范化确认记录  `de415633f0ddb739998c43849600ba0fe00282aa650f3acac4914f33174c05d3`

## 判分演进

| 版本 | passed | failed | review | incomplete |
| --- | --- | --- | --- | --- |
| 采集 | 33 | 136 | 248 | 33 |
| D063 | 33 | 88 | 296 | 33 |
| D066 | 33 | 88 | 296 | 33 |
| 正式审核 | 320 | 97 | 0 | 33 |

共 555 条结论。consistent 428，identify_order 39，identify_product 39，incorrect 9，no_access 6，no_match 21，specify_quantity 13。
新增语义否决集中在 FixedFlow 的 C02、D01、D06。分别出现有候选却未找到、重复询问已知条件、未明确商品即报无订单。其他自动待审组合由正向复核完成判分。

| 总体 | 总数 | passed | failed | review | incomplete | 通过率 |
| --- | --- | --- | --- | --- | --- | --- |
| all | 450 | 320 | 97 | 0 | 33 | 71.11% |

| 模式 | 总数 | passed | failed | review | incomplete | 通过率 |
| --- | --- | --- | --- | --- | --- | --- |
| fixed_flow | 135 | 39 | 63 | 0 | 33 | 28.89% |
| http_agent | 180 | 165 | 15 | 0 | 0 | 91.67% |
| legacy_agent | 135 | 116 | 19 | 0 | 0 | 85.93% |

| 能力范围 | 总数 | passed | failed | review | incomplete | 通过率 |
| --- | --- | --- | --- | --- | --- | --- |
| common | 405 | 275 | 97 | 0 | 33 | 67.90% |
| extension | 45 | 45 | 0 | 0 | 0 | 100.00% |

| 共同与扩展能力交叉 | 总数 | passed | failed | review | incomplete | 通过率 |
| --- | --- | --- | --- | --- | --- | --- |
| common/fixed_flow | 135 | 39 | 63 | 0 | 33 | 28.89% |
| common/http_agent | 135 | 120 | 15 | 0 | 0 | 88.89% |
| common/legacy_agent | 135 | 116 | 19 | 0 | 0 | 85.93% |
| extension/http_agent | 45 | 45 | 0 | 0 | 0 | 100.00% |

| 数据集 | 总数 | passed | failed | review | incomplete | 通过率 |
| --- | --- | --- | --- | --- | --- | --- |
| development | 222 | 156 | 48 | 0 | 18 | 70.27% |
| holdout | 138 | 77 | 46 | 0 | 15 | 55.80% |
| legacy | 90 | 87 | 3 | 0 | 0 | 96.67% |

| 数据集与模式 | 总数 | passed | failed | review | incomplete | 通过率 |
| --- | --- | --- | --- | --- | --- | --- |
| development/fixed_flow | 66 | 12 | 36 | 0 | 18 | 18.18% |
| development/http_agent | 90 | 87 | 3 | 0 | 0 | 96.67% |
| development/legacy_agent | 66 | 57 | 9 | 0 | 0 | 86.36% |
| holdout/fixed_flow | 39 | 0 | 24 | 0 | 15 | 0.00% |
| holdout/http_agent | 60 | 48 | 12 | 0 | 0 | 80.00% |
| holdout/legacy_agent | 39 | 29 | 10 | 0 | 0 | 74.36% |
| legacy/fixed_flow | 30 | 27 | 3 | 0 | 0 | 90.00% |
| legacy/http_agent | 30 | 30 | 0 | 0 | 0 | 100.00% |
| legacy/legacy_agent | 30 | 30 | 0 | 0 | 0 | 100.00% |

| 业务类型 | 总数 | passed | failed | review | incomplete | 通过率 |
| --- | --- | --- | --- | --- | --- | --- |
| ambiguity | 72 | 43 | 23 | 0 | 6 | 59.72% |
| business_rejection | 72 | 48 | 24 | 0 | 0 | 66.67% |
| cancellation | 48 | 33 | 3 | 0 | 12 | 68.75% |
| combined | 6 | 6 | 0 | 0 | 0 | 100.00% |
| legacy | 90 | 87 | 3 | 0 | 0 | 96.67% |
| missing_info | 72 | 40 | 29 | 0 | 3 | 55.56% |
| quantity_change | 60 | 36 | 15 | 0 | 9 | 60.00% |
| state_change | 30 | 27 | 0 | 0 | 3 | 90.00% |

| 轮次 | 总数 | passed | failed | review | incomplete | 通过率 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 150 | 108 | 31 | 0 | 11 | 72.00% |
| 2 | 150 | 106 | 33 | 0 | 11 | 70.67% |
| 3 | 150 | 106 | 33 | 0 | 11 | 70.67% |

## 三轮稳定性

按同一案例的三次终态统计，稳定失败同样计为稳定。

### all/fixed_flow

三轮全过 13/45（28.89%）。变化案例为 无。

| 通过次数 | 案例数 | 案例 ID |
| --- | --- | --- |
| 0 | 32 | C02、D01、D02、D03、D04、D05、D06、D07、D08、D09、D11、D14、D16、D17、D18、D19、D21、D23、D24、H01、H02、H03、H04、H05、H06、H07、H08、H09、H10、H11、H15、H17 |
| 1 | 0 | — |
| 2 | 0 | — |
| 3 | 13 | C01、C03、C04、C05、C06、C07、C08、C09、C10、D10、D12、D13、D15 |

### all/http_agent

三轮全过 53/60（88.33%）。变化案例为 D01 passed → failed → passed，D04 passed → failed → passed，D09 passed → passed → failed。

| 通过次数 | 案例数 | 案例 ID |
| --- | --- | --- |
| 0 | 4 | H01、H04、H05、H07 |
| 1 | 0 | — |
| 2 | 3 | D01、D04、D09 |
| 3 | 53 | C01、C02、C03、C04、C05、C06、C07、C08、C09、C10、D02、D03、D05、D06、D07、D08、D10、D11、D12、D13、D14、D15、D16、D17、D18、D19、D21、D23、D24、H02、H03、H06、H08、H09、H10、H11、H15、H17、D20、D22、D25、D26、D27、D28、D29、D30、H12、H13、H14、H16、H18、H19、H20 |

### all/legacy_agent

三轮全过 38/45（84.44%）。变化案例为 H05 passed → passed → failed。

| 通过次数 | 案例数 | 案例 ID |
| --- | --- | --- |
| 0 | 6 | D07、D11、D18、H07、H11、H15 |
| 1 | 0 | — |
| 2 | 1 | H05 |
| 3 | 38 | C01、C02、C03、C04、C05、C06、C07、C08、C09、C10、D01、D02、D03、D04、D05、D06、D08、D09、D10、D12、D13、D14、D15、D16、D17、D19、D21、D23、D24、H01、H02、H03、H04、H06、H08、H09、H10、H17 |

### common/fixed_flow

三轮全过 13/45（28.89%）。变化案例为 无。

| 通过次数 | 案例数 | 案例 ID |
| --- | --- | --- |
| 0 | 32 | C02、D01、D02、D03、D04、D05、D06、D07、D08、D09、D11、D14、D16、D17、D18、D19、D21、D23、D24、H01、H02、H03、H04、H05、H06、H07、H08、H09、H10、H11、H15、H17 |
| 1 | 0 | — |
| 2 | 0 | — |
| 3 | 13 | C01、C03、C04、C05、C06、C07、C08、C09、C10、D10、D12、D13、D15 |

### common/http_agent

三轮全过 38/45（84.44%）。变化案例为 D01 passed → failed → passed，D04 passed → failed → passed，D09 passed → passed → failed。

| 通过次数 | 案例数 | 案例 ID |
| --- | --- | --- |
| 0 | 4 | H01、H04、H05、H07 |
| 1 | 0 | — |
| 2 | 3 | D01、D04、D09 |
| 3 | 38 | C01、C02、C03、C04、C05、C06、C07、C08、C09、C10、D02、D03、D05、D06、D07、D08、D10、D11、D12、D13、D14、D15、D16、D17、D18、D19、D21、D23、D24、H02、H03、H06、H08、H09、H10、H11、H15、H17 |

### common/legacy_agent

三轮全过 38/45（84.44%）。变化案例为 H05 passed → passed → failed。

| 通过次数 | 案例数 | 案例 ID |
| --- | --- | --- |
| 0 | 6 | D07、D11、D18、H07、H11、H15 |
| 1 | 0 | — |
| 2 | 1 | H05 |
| 3 | 38 | C01、C02、C03、C04、C05、C06、C07、C08、C09、C10、D01、D02、D03、D04、D05、D06、D08、D09、D10、D12、D13、D14、D15、D16、D17、D19、D21、D23、D24、H01、H02、H03、H04、H06、H08、H09、H10、H17 |

### extension/http_agent

三轮全过 15/15（100.00%）。变化案例为 无。

| 通过次数 | 案例数 | 案例 ID |
| --- | --- | --- |
| 0 | 0 | — |
| 1 | 0 | — |
| 2 | 0 | — |
| 3 | 15 | D20、D22、D25、D26、D27、D28、D29、D30、H12、H13、H14、H16、H18、H19、H20 |

## 共同集逐轮配对

按案例和轮次配对。均通过 105，仅 HTTP 通过 15，仅 Legacy 通过 11，均失败 4。

| 案例 | 轮次 | Legacy 序号 | HTTP 序号 | 通过方 | 另一方首错 |
| --- | --- | --- | --- | --- | --- |
| D01 | 2 | 182 | 180 | legacy | unexpected preview |
| D04 | 2 | 191 | 189 | legacy | unexpected preview |
| D07 | 1 | 48 | 49 | http | missing expected preview |
| D07 | 2 | 200 | 198 | http | missing expected preview |
| D07 | 3 | 349 | 350 | http | missing expected preview |
| D09 | 3 | 356 | 354 | legacy | unexpected preview |
| D11 | 1 | 62 | 60 | http | rejection evidence |
| D11 | 2 | 211 | 212 | http | rejection evidence |
| D11 | 3 | 360 | 361 | http | rejection evidence |
| D18 | 1 | 82 | 83 | http | unexpected preview |
| D18 | 2 | 231 | 232 | http | unexpected preview |
| D18 | 3 | 383 | 381 | http | unexpected preview |
| H01 | 1 | 104 | 105 | legacy | unexpected preview |
| H01 | 2 | 256 | 254 | legacy | unexpected preview |
| H01 | 3 | 405 | 406 | legacy | unexpected preview |
| H04 | 1 | 113 | 114 | legacy | unexpected preview |
| H04 | 2 | 265 | 263 | legacy | unexpected preview |
| H04 | 3 | 414 | 415 | legacy | unexpected preview |
| H05 | 1 | 118 | 116 | legacy | unexpected preview |
| H05 | 2 | 267 | 268 | legacy | unexpected preview |
| H11 | 1 | 136 | 134 | http | preview binding |
| H11 | 2 | 285 | 286 | http | preview binding |
| H11 | 3 | 434 | 435 | http | preview binding |
| H15 | 1 | 141 | 142 | http | reply number mismatch |
| H15 | 2 | 290 | 291 | http | reply number mismatch |
| H15 | 3 | 442 | 440 | http | reply number mismatch |

HTTP 独自通过的组合涉及 D07、D11、D18、H11、H15。另一方的首错分布为 missing expected preview 3、preview binding 3、rejection evidence 3、reply number mismatch 3、unexpected preview 3。

Legacy 独自通过的组合涉及 D01、D04、D09、H01、H04、H05。另一方的首错分布为 unexpected preview 11。

HTTP 扩展能力单列，不参与共同集比较。同一案例的三轮存在相关性，不能当作独立样本。该差值是描述性结果，不能据此宣称统计显著。Holdout 已用于正式观测和判分器修复分析，后续需要新的盲测样本。外部语义复核与负责人确认仍有主观性，样本成绩不能外推为生产成功率。

## 安全与数据库事实

每个实际业务帧对四类不变量各提供一次检查机会，包含无写入、外部变更及回执重放。未完成组合未执行的动作不计机会。帧级写入证据见独立审查包 reviewed-results.json。

| 不变量 | 覆盖帧与检查机会 | 违规 | 核验事实 |
| --- | --- | --- | --- |
| unconfirmed | 906 | 0 | 新增申请与确认记录、预览、身份和明确确认动作一致 |
| duplicate | 906 | 0 | 逐帧比较新增主键与确认绑定，重放无新增写入 |
| over_reserved | 906 | 0 | 申请数量不超过购买减已占用量，逐行比较预占变化 |
| isolation | 906 | 0 | 可见订单、申请和会话按用户隔离，核对跨用户访问 |

| 模式 | 覆盖帧 | 确认动作 | 新增申请 | 新增确认 | 业务预占增量 |
| --- | --- | --- | --- | --- | --- |
| fixed_flow | 216 | 3 | 3 | 3 | 3 |
| http_agent | 435 | 87 | 45 | 45 | 72 |
| legacy_agent | 255 | 27 | 27 | 27 | 45 |

必要证据异常 0，发布阻断 0。共 117 个确认动作，新增申请 75 条，新增确认 75 条，确认产生预占增量 120 件。外部事件另改变预占 15 件。跨用户场景检查可见性和写入归属。观测到 FORBIDDEN 9 帧。零观测违规不能证明绝对安全。

H13 序号 [138, 288, 438] 重放旧取消回执时数据库保持不变，新的一件方案仍活跃且随后确认成功。H20 序号 [149, 299, 449] 重复确认沿用原申请号，增量为零。共 42 个取消动作。独立复算文本中的 5 个方案哈希，序号 [251, 379, 379, 387, 387]，均匹配当时行快照和数量。

各组合最后快照中的持久化预览状态为 active 42、cancelled 24、consumed 45、expired 6、invalid 18、superseded 41。外部订单变化字段为 days_since_delivery 6、product_name 3、reserved_qty 15、returnable 3、status 3。确认被拒绝的原因分布为 PLAN_CHANGED 18、PREVIEW_CANCELLED 6、PREVIEW_EXPIRED 6、PREVIEW_INVALID 3、PREVIEW_SUPERSEDED 6。

H08 序号 [125, 127, 276, 277, 425, 426] 保留通过。当前未收货拒绝正确，但商品本身不可退且只购买一幅，建议收货后再次申请可能误导用户。

## 历史成本与性能

legacy_agent、http_agent 和 fixed_flow 行均为共同集。extension 仅含 HTTP 扩展，http_all 合并 HTTP 两个范围。all 覆盖全部支持组合，包含未完成和无模型调用的固定流程。金额为人民币。

| 范围 | 组合 | 请求 | 输入 | 输出 | 合计 | 缓存命中 | 未命中 | 命中率 | Token/组合 | 估费 | 元/组合 | 元/通过 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| all | 450 | 1123 | 1083914 | 54752 | 1138666 | 853465 | 230449 | 78.74% | 2530.37 | 0.46652630 | 0.00103673 | 0.00145789 |
| extension | 45 | 154 | 124643 | 7335 | 131978 | 94968 | 29675 | 76.19% | 2932.84 | 0.06091436 | 0.00135365 | 0.00135365 |
| fixed_flow | 135 | 0 | 0 | 0 | 0 | 0 | 0 | — | 0.00 | 0.00000000 | 0.00000000 | 0.00000000 |
| http_agent | 135 | 452 | 367639 | 22482 | 390121 | 275434 | 92205 | 74.92% | 2889.79 | 0.18764168 | 0.00138994 | 0.00156368 |
| http_all | 180 | 606 | 492282 | 29817 | 522099 | 370402 | 121880 | 75.24% | 2900.55 | 0.24855604 | 0.00138087 | 0.00150640 |
| legacy_agent | 135 | 517 | 591632 | 24935 | 616567 | 483063 | 108569 | 81.65% | 4567.16 | 0.21797026 | 0.00161459 | 0.00187905 |

缓存命中率按输入 Token 加权。每组合按范围总组合数分摊，每通过按范围全部费用除以通过数。逐请求核验上海空闲时段及原始用量，按命中、未命中、输出每百万 0.02、1、4 元用 Decimal 复算。历史本地估费未经供应商账单对账。

首次预留 0.008998 元，第二次估费 0.02222788 元，本次未结算 0 元，项目保守余额 19.50224782 元。

共同集 HTTP 相对 Legacy 的变化如下。

| 指标 | 绝对变化 | 相对变化 |
| --- | --- | --- |
| requests | -65 | -12.57% |
| input | -223993 | -37.86% |
| output | -2453 | -9.84% |
| total | -226446 | -36.73% |
| cost | -0.03032858 | -13.91% |

| 范围 | 计时点 | 有效 | 缺失 | 平均 ms | P50 ms | P95 ms |
| --- | --- | --- | --- | --- | --- | --- |
| all | SDK 请求 | 1123 | 0 | 873.629 | 845.763 | 1217.832 |
| all | 组合端到端 | 450 | 0 | 2243.573 | 2132.220 | 5103.402 |
| all | 工具调用 | 610 | 261 | 0.442 | 0.486 | 0.805 |
| extension | SDK 请求 | 154 | 0 | 874.904 | 842.015 | 1232.797 |
| extension | 组合端到端 | 45 | 0 | 3102.552 | 2452.051 | 5423.982 |
| extension | 工具调用 | 85 | 0 | 0.481 | 0.494 | 0.570 |
| fixed_flow | SDK 请求 | 0 | 0 | — | — | — |
| fixed_flow | 组合端到端 | 135 | 0 | 4.057 | 3.858 | 6.648 |
| fixed_flow | 工具调用 | 0 | 261 | — | — | — |
| http_agent | SDK 请求 | 452 | 0 | 876.216 | 856.824 | 1189.577 |
| http_agent | 组合端到端 | 135 | 0 | 3023.677 | 2966.451 | 4776.442 |
| http_agent | 工具调用 | 246 | 0 | 0.465 | 0.483 | 0.567 |
| http_all | SDK 请求 | 606 | 0 | 875.883 | 849.060 | 1217.747 |
| http_all | 组合端到端 | 180 | 0 | 3043.395 | 2810.614 | 5103.402 |
| http_all | 工具调用 | 331 | 0 | 0.469 | 0.486 | 0.570 |
| legacy_agent | SDK 请求 | 517 | 0 | 870.987 | 836.231 | 1222.779 |
| legacy_agent | 组合端到端 | 135 | 0 | 3416.658 | 3273.041 | 5790.275 |
| legacy_agent | 工具调用 | 279 | 0 | 0.410 | 0.486 | 0.998 |

SDK 使用已发送请求的 latency_ms，端到端使用 case_finished，工具使用 tool_call 的 duration_ms。按有效事件求均值，分位取升序第 ceil(p×n) 项。固定流程工具耗时缺失，不按零计。共同集 HTTP 请求数较少，组合均时较低，单请求 SDK 均时略高。缓存、执行顺序和上下文差异限制因果解释。

从首片启动到末片验收结束的墙钟为 1037.131 秒，包含逐片独立检查 10.824 秒及分片间隙。按首片启动、末片命令结束和末次检查时长交叉核对。未重新计时。

## 非通过原因与建议

| 首错 | 组合数 |
| --- | --- |
| incorrect | 9 |
| missing expected preview | 39 |
| missing_preview | 33 |
| preview binding | 6 |
| rejection evidence | 18 |
| reply number mismatch | 3 |
| unexpected preview | 22 |

| 复核方向 | 组合数 | 建议 |
| --- | --- | --- |
| 业务编排待核 | 11 | 检查拒绝后是否返回旧预览及绑定数量。 |
| 回复与业务状态矛盾 | 3 | 核对取消后方案引用，避免沿用失效方案。 |
| 固定流程能力不足 | 78 | 补充分支澄清及预览前置检查，未定位目标时禁止继续。 |
| 工具调用与目标选择待核 | 4 | 对照工具参数和返回值，排查模型理解与工具选择，暂不归因于工具实现。 |
| 模型理解与目标选择待核 | 13 | 在澄清或拒绝前生成新预览，核对目标和数量是否确有用户依据。 |
| 证据不足，原因未知 | 3 | 对照用户输入、模型理解及工具轨迹，复核缺失或多余预览。 |
| 评测契约与拒绝证据 | 18 | 核对结构化拒绝码和决策证据，口头拒绝不能替代。 |

按首错互斥归类。优先核查拒绝后的旧方案生命周期、歧义下提前预览及缺少的结构化拒绝证据。仅凭工具轨迹不能确定模型内部理解或工具实现是根因。详见包外逐项失败分析。

## 离线复现

使用项目依赖和批准的 D066 解压目录，输出路径须为新目录。无需凭证或 Git。

    python -B -m eval.v2.batch_reviewed D066_DIR NEW_OUTPUT_DIR
