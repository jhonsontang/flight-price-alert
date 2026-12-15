# 机票价格提醒

每天查一次 Google Flights(通过 SerpApi),把每个报价换算成**有效价**再比较:

有效价 = 票价 + 预计托运行李费 + 票价 × (100 − 平台可靠性分) / 100 × 风险系数 + 分开出票/不可退等政策加价

平台分低于 `min_seller_score` 的报价直接排除(比如 Mytrip、Gotogate 默认 40 分)。
**目标价和预测**(不手动填目标价时自动计算):
- 历史价格 = Google 近 60 天该航线价格走势 + 本工具每天记录的价格
- 自动目标价 = min(Google 常见价格区间下限, 历史价格第 25 百分位)
- 趋势 = 最近 21 天价格的线性斜率,推算 14 天后的价格

提醒条件(任一满足):低于目标价;低于历史均价且价格在上涨;追平历史最低;有效价比本地最低再降 5%。
价格在跌时会建议“再等等”。注意:趋势预测只是简单外推,不保证准确。

## 文件
- `config.yaml`:航线、日期、目标价、提醒方式(改这个)
- `sellers.yaml`:订票平台评分表和理由(可以按自己经验改分)
- `flight_alert.py`:主程序;`python flight_alert.py --demo` 用虚构样例数据演示
- `.github/workflows/flight-alert.yml`:放到 GitHub 私有仓库后每天自动跑

## 需要准备
1. SerpApi 账号(免费 250 次/月),拿到 API key
2. 提醒方式二选一:
   - 手机推送:装 ntfy App,订阅一个难猜的 topic 名,填进 `config.yaml`
   - 邮件:准备一个能发信的 SMTP 账号(如 Gmail 应用专用密码)
3. 运行位置:GitHub 私有仓库 + Actions(免费、电脑关机也能跑),把 key 放进仓库 Secrets
