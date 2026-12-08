# 全球四资产 ETF 周频风险平价

**策略版本 1.0.0** · 固定一半风险资产＋风险平价。以东方证券全球大类资产配置 I 为研究起点，冻结的是本地验证过的固定风险腿周频规则。

| 标的 | 代码 | 调仓时的配置 |
| --- | --- | --- |
| 中证800 ETF | 515800.SH | 三类风险资产合计 50%，按风险平价分配 |
| 纳指100 ETF | 513100.SH | 同上 |
| 黄金 ETF | 518880.SH | 同上 |
| 7–10 年政金债 ETF | 511520.SH | 50% |

把三类风险资产分别与政金债各按一半组成三个虚拟组合。虚拟组合在每次调仓收盘恢复 50/50，期间按日收益自然漂移。每周最后一个交易日收盘后，用三个虚拟组合过去 252 个交易日的日收益估计协方差，指数加权半衰期为 60 个交易日。求等风险贡献权重，把三组债券头寸合并为 50%，在下一交易日收盘执行目标。交易日以输入的上交所日历为准。

## 运行

使用 Python 3.10 安装。输入和回测输出默认放在 Git 忽略的 `inputs/` 和 `runs/`。

```powershell
python -m pip install .
python -m etf_risk_parity plan --closes inputs/etf_closes.csv --calendar inputs/calendar.csv --as-of 2026-11-13
python -m etf_risk_parity backtest --closes inputs/etf_closes.csv --calendar inputs/calendar.csv --output runs/etf
```

`plan` 输出带信号日期、下一交易日日期和四只 ETF 目标权重的 JSON。非调仓信号日返回 `not_due`。信号日需要当日收盘数据以及下一开市日的日历记录。目标权重可供模拟账户接入。当前入口与券商账户之间通过目标 JSON 交接。

`backtest` 生成 `daily.csv`、`targets.csv` 和 `summary.json`。默认从首个有效目标开始。用 `--start` 指定现金建仓日，用 `--end` 截取截止日期，可用 `--capital` 指定初始资金。盘中估值、手数取整、排队和部分成交由账户执行层处理，当前回测采用复权收盘价和金额份额。

## 8001 模拟账户

接入使用 `127.0.0.1:8001`，策略身份为 `global_etf_risk_parity_weekly`，采用 qmt_gate 的 shared ETF 账户。先确认四只 ETF 的共享登记及该策略现金归属，专用令牌通过本机环境变量 `ETF_RISK_PARITY_QMT_TOKEN` 注入。命令行只显示是否配置令牌。

```powershell
python -m etf_risk_parity.sim status
python -m etf_risk_parity.sim preview --closes inputs/etf_closes.csv --calendar inputs/calendar.csv --as-of YYYY-MM-DD
```

`--as-of` 是本周最后一个开市日。收盘数据和日历应更新到该信号日及其后首个开市日。预演只发 GET，在调仓日连续竞价时段用实时盘口展示自有持仓、可卖量及预计差额。实际买入数量等卖款、费用及持仓核对后重新计算。柜台断连、数据或账户缺失时会显示阻塞原因。

收到本次计划的实际下单授权后，由操作者在调仓日用 `execute`、同样三个输入参数和 `--approved-plan <plan_digest>` 执行。任何连续竞价时段都可开始。卖单用实时买一，买单用实时卖一。午休保留并检查原委托，连续竞价结束后停止新单。剩余委托按原请求身份核对，部分成交后只按已确认终态的剩余量续单。

盘后运行 `python -m etf_risk_parity.sim reconcile --date YYYY-MM-DD`。它读取该策略的原订单与成交、已确认费用、收盘账户观察和当日未复权收盘价，核对现金及自有份额。8001 需要已有同日收盘后的柜台观察，且订单和费用已确认。执行及对账文件在用户目录的 `.global-etf-risk-parity-weekly/sim-8001/`，同一天的重启沿用这个目录。

执行和恢复逻辑参考[国盛共享持仓周频执行](https://github.com/wujiancheng622/six-cycle-etf-rotation/tree/8fd7c06c3e3151f8ae3eba179f29321dc439eec5)，成交费用与收盘账务的核对按 V12 的口径实现。

周频定时预演入口为 `python -B -m etf_risk_parity.weekly_preview`。它从 8001 的交易日记录判断每周首个开市日，用已核对的价格序列和最新完结日线计算权重。卖出按实时买一，买入按实时卖一。估算的买入资金与剩余现金以卖单按计划成交、费用预留扣除、卖款确认可用为前提。结果和可重现的输入保存在 `runs/weekly_preview/YYYY-MM-DD/`。同日已有完成的预演时，后续调度直接跳过。

## 输入

`etf_closes.csv` 按交易日期升序，每个开市日一行。四列是可连续计算日总收益的复权收盘价，报价基点可不同。确认数据已收盘再生成目标。

```text
date,515800.SH,513100.SH,518880.SH,511520.SH
```

`calendar.csv` 只有 `date` 一列，填写上交所的开市日期，升序且无重复。两个文件使用 `YYYY-MM-DD`。真实 ETF 从 2022-11-01 起提供报价可复现研究中的完整预热，预热按月末信号、下一交易日收盘恢复虚拟组合，2024-01-02 起执行周频。给出较短的滚动历史时，窗口须覆盖首个可确定的虚拟组合复位及其后 252 个交易日日收益。若文件首日就是复位日，则从该日开始计数。

长历史复算增加 `H00906.CSI` 和 `CHINABOND_POLICY_WEALTH` 两列。历史虚拟组合从 2013-12-02 预热，2015-01-05 起执行周频。中证800于 2020-01-02 收盘从全收益指数切换至 ETF，政金债于 2022-11-01 收盘从财富指数切换至 ETF。切换日旧载体计价到收盘，再按新载体入账并计两侧费用。纳指和黄金的可用历史沿用场内 ETF。早期指数代理段用于评估历史暴露。

## 冻结回测与复算

初始资金 100 万元。佣金万 0.5，每笔最低 5 元，单边滑点 5 bp。最大回撤按日净值高水位计算，净年化按日历跨度折算。

| 区间 | 扣费净年化 | 最大回撤 |
| --- | ---: | ---: |
| 2015 年初至 2026-11-19，含早期指数代理 | 8.92% | 7.00% |
| 2022-11-01 至 2026-11-19，真实 ETF 现金重启 | 11.61% | 7.01% |
| 2024-01-02 至 2026-11-19，信号与持仓均用真实 ETF | 12.67% | 7.01% |
| 2015 年初至 2023-12-29，含早期指数代理 | 7.74% | 5.92% |

研究行情和参考账本留在原研究目录。持有该目录时，可复算三个完整账本并导出输入。该验证入口复用原数据载入器，需要另装 PyMuPDF。

```powershell
python -m unittest discover -s tests
python tools/verify_reference.py --research-dir ../orient_global_i_research_20261119 --export-inputs inputs
python -m etf_risk_parity backtest --closes inputs/history_closes.csv --calendar inputs/calendar.csv --start 2022-11-01 --output runs/etf-from-2022
```

[东方证券原报告](https://pdf.dfcfw.com/pdf/H301_AP202601151817046107_1.pdf)
