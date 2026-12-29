# APISync

**APISync** 是一个面向 **New API（v1.0.0-rc.53+）** 站长的**多上游自动同步与定价风控总控台**，提供 Web 管理界面与 CLI 入口，帮助安全、幂等、可控地将多家标准 New API 上游的分组、模型、渠道与定价镜像同步至主站。

> 协议：MIT License · 作者：Bill

---

## 一句话大白话：这个项目是干什么的？

如果你完全不懂电脑或代码，可以这样理解它——**它就是给「AI 中转站」请的一位 24 小时全自动大管家**。

你可以把自己的 AI 网站（New API）想象成一家**「AI 超市」**，把给你供货的各家接口商想象成**「批发商」**：

- **以前靠人工**：批发商每次上新模型（比如新的聊天、画图、做视频 AI）、改价格或者下架商品，你都得自己去一家家查价、拿计算器算加价、再到后台一条条手工修改，不仅麻烦，还很容易算错价亏本。
- **装上 APISync 之后**：
  1. **自动进货与跟着改价**：你只要定好规矩（比如「在进价基础上统一加价 50%」），它就会定时去各家批发商巡查——有新模型自动上架、批发商涨跌价自动同步改价，而且支持同时管好几家批发商，彼此互不干扰。
  2. **绝不乱删、不怕标错价亏本**：万一某家批发商临时抽风把价格标成 0 元、或者价格突然暴涨暴跌，大管家会立刻触发「保险丝」拦住不让上架，还会先观察几轮再决定是否下架，改价也支持一键撤回到上一版。
  3. **自动对账算毛利**：它能定期把「你付给批发商的成本」和「客户付给你的收入」放在一张表里核对，一眼看清每款模型是赚是赔；一旦发现倒挂亏钱，立刻发消息提醒你甚至自动止损。
  4. **全程网页点一点就行**：不用懂代码、也不用天天敲黑框命令，打开浏览器里的中文总控台，像看汽车仪表盘一样就能完成预览、同步、改价和查账。

---

## 与 New API 内置价格同步的区别：为什么要用 APISync？

New API 后台本身已经提供了「上游倍率同步」功能，但它与 APISync 解决的是两个不同层级的问题：

- **New API 内置同步** = **手动按需拉取一次基础价格表**（把上游的基础倍率拉到本地对比并手动勾选应用）。
- **APISync** = **7×24 全自动运营 + 渠道托管 + 防亏本风控 + 真实账单对账闭环**。

| 对比维度 | New API 内置「上游倍率同步」 | APISync（本工具） |
|---|---|---|
| **同步方式** | 人工进后台拉取差异、手动勾选确认 | **全自动定时巡检** + 支持随时一键 Dry-Run 演练预览 |
| **加价与毛利控制** | 按上游基础倍率对齐，需另行维护加价 | **内置加价引擎**：自动按「上游分组倍率 × 你的加价倍数」同步 `GroupRatio`，支持分分组/单模型独立加价，后台直接对比「上游成本 vs 主站实售价」 |
| **多上游防冲突** | 同名模型共用全局价格，多上游不同进价容易互相覆盖 | **多上游隔离与前缀托管**：各上游独立分组与前缀、单上游故障隔离，且**绝不覆盖你原有的手工渠道与手工定价** |
| **渠道与协议自动化** | 只同步价格，不建渠道、不加减模型、不切协议 | **价格 + 渠道 + 前台菜单一体化联动**：自动建渠道与补 Key、同步渠道模型列表、自动识别并设置渠道协议（如生图自动 `24 Gemini`）、严格保证「先写价再开渠道，先停渠道再清价」 |
| **防亏本安全护栏** | 缺少自动熔断与防误删，上游返回 0 元或抽风时易直接覆盖 | **多重保险丝**：单轮/累计实售价联合熔断、最低实售价底价护栏、连续缺失下架防抖、24h 下架比例熔断、「先涨后降」写入顺序 + **受管键级快照一键回滚** |
| **复杂计费与视频模型** | 以常规 Token 倍率与按次价为主 | 完整镜像 `tiered_expr` 阶梯价，并内置**通用视频任务插件（`/v1/videos`）**，支持多上游按秒/分辨率/按次计费及失败自动全额退费 |
| **真实账单对账与止损** | 无账单核对能力，上游暗改计费口径时不易察觉 | **自动对账算毛利**：拿上游真实消费账单与主站实收逐模型核对，倒挂亏损即时告警（Telegram/飞书/钉钉/企微）并支持止损隔离 |

### 什么情况推荐用它？

- **如果只是自用小站**、只接 1 家稳定上游、偶尔手动核对一次价格 → **用 New API 内置同步就够了**。
- **如果你是对外运营或多上游站长**：同时接了多家 New API 上游，不想每天盯着各家调价、不想手工建渠道改模型名、更不想因为上游抽风标错价一觉醒来亏本 → **APISync 就是专门为你设计的**。

---

## 运行截图预览

> 以下截图来自本地演示环境（已使用模拟线路与示例数据，不含任何真实站点或密钥）。

### 1. 总览与操作看板（多上游状态、快捷演练/同步、防亏本拦截与运行明细）

![总览与操作看板](docs/screenshots/dashboard-overview.png)

### 2. 分组、渠道协议与扣费核对（实时倍率对比、一键切换协议、上游 vs 主站实售价对照）

![分组、渠道协议与扣费核对](docs/screenshots/channels-pricing.png)

### 3. 账单对账与快照回滚（成本/实收/毛利明细、止损隔离区与受管键级回滚）

![账单对账与快照回滚](docs/screenshots/billing-reconcile.png)

---

## 核心特性

- **多上游隔离接入**：支持同时接入多家标准 New API 上游，支持「手工录密（按分组录入 `sk-`）」与「自动模式（系统令牌自动建 Key + 对账）」；单上游故障或熔断相互隔离。
- **智能渠道协议识别与覆盖**：
  - 演练、新建、原地 `PATCH` 更新与回读校验共用统一决策引擎：
    1. `channel_type_overrides` 人工覆盖（最高优先级，常用编号：`1`=OpenAI、`14`=Anthropic、`24`=Gemini）；
    2. 全图片模态且全部支持 `gemini` 端点的分组自动设为 `24 Gemini`；
    3. 上游端点字段缺失或异常时记为未知（不丢弃模型），已有渠道保持原类型防抖动；
    4. 其他情况维持默认 `1 OpenAI`（保障通用视频插件及存量业务）。
  - Web 总控台分组表内直接提供「渠道协议」下拉框一键切换（支持 `1 OpenAI` / `14 Anthropic` / `24 Gemini` 及自定义编号，直接写入 `channel_type_overrides` 配置）。
- **纯镜像定价 & 联合熔断防亏本**：
  - 自动镜像上游 `ModelPrice`、`ModelRatio`、`CompletionRatio` 及线性/视频/固定按次音频 `tiered_expr`；
  - 写入主站采用「先涨后降」确定性有序步骤，支持受管键级快照回滚，绝不覆盖手工定价；
  - 单轮与累计最终实售价联合熔断、最低实售价底价护栏、连续缺失下架防抖与 24h 下架比例熔断。
- **内置外部文档价目源（按上游分组在架模型清单定向查价 + 可选 AI 定时自动跟进与双重复检）**：
  - 针对部分仅在网页文档/表格中标价的上游，总控台「定价与白名单」页内置「导入/解析文档价」与「配置 AI 中转站」功能：先读取该上游已配分组的 `/v1/models`（未录分组 Key 时暂用上游 `/api/pricing` 未排除分组清单）拿到权威在架模型名单，再按名单定向到文档查价并自动忽略未上架模型；
  - 支持直接粘贴表格（TSV/CSV/Markdown/HTML/JSON）或抓取公开 HTTPS 文档网址；可填写任意 OpenAI 兼容中转站地址与 API Key（一键拉取 `/v1/models` 可用模型，Key 使用 AES-256-GCM 密文绑定域名落库，绝不写进 `config.json`），开启**定时巡检 AI 自动跟进**：文档内容与上游分组模型清单均未变化时 0 调用，发生变动时自动执行**「AI 第 1 轮定向查价 → AI 第 2 轮内部比对复检 → 程序白名单截断与原文数字/单位硬核对 + 防模型数骤降保护」**；
  - 同步时与上游实时 `/api/pricing` 交叉互验：**计费形态冲突或价差 ≥ 3 倍自动单模型拦截告警**，正常差异取高防倒挂，全程受底价护栏与联合熔断保护。
- **托管通用视频任务插件**：内置品牌中性的 `plugins/universal-video-relay.js`（`/v1/videos`），支持多上游带前缀模型共存、按秒/分辨率/按次计费以及任务失败自动全额退费。
- **账单对账与止损隔离**：支持自动模式上游拉取真实消费账单与主站实收比对，识别倒挂亏损并支持人工解除隔离。
- **开箱即用 7 步实时引导**：总控台内置「🧭 开箱引导」实时进度向导（主站连通核验 → 添加上游 → 录入分组 Key/令牌 → 设置加价倍数 → 可选外部文档查价 → Dry-Run 演练 → 正式同步与开启定时巡检），每步直达对应操作按钮，全部就绪后自动收起并可随时从顶栏重新呼出。
- **高安全标准**：
  - 凭据使用 **AES-256-GCM** 加密落库，密文绑定站点域名、账号与分组 AAD；
  - 严格禁止外网重定向、拒绝内网/回环 IP（防 SSRF）；
  - Web 控制台采用零内联 JS/CSS 严格 CSP、CSRF 保护与登录限速，容器以非 root 只读文件系统运行。

---

## 快速开始（Docker Compose）

### 1. 准备配置与密钥

```sh
git clone https://github.com/billcheungcn-netizen/APISync.git
cd APISync

mkdir -p data secrets
cp config.example.json data/config.json
cp .env.example .env

# 生成 32 字节主加密密钥（请妥善单独备份，切勿覆盖）
python3 -c "import os; open('secrets/vault.key', 'wb').write(os.urandom(32))"
chown -R 10001:10001 data secrets
chmod 400 secrets/vault.key
```

### 2. 修改配置

- 编辑 `.env`：填写 `WEB_ADMIN_PASSWORD`（总控台登录密码）和 `LOCAL_ACCESS_TOKEN`（主站 New API 管理员系统令牌）。
- 编辑 `data/config.json`：
  - 将 `local_site.base_url` 与 `local_site.allowed_hosts` 改为你的主站 HTTPS 域名（如 `https://api.yourdomain.com`），填写管理员 `user_id`；
  - 在 `upstreams` 中配置你的上游站点地址与加价倍数（也可启动后直接在 Web 界面添加/编辑上游）。

### 3. 启动服务

```sh
docker compose up -d --build
```

默认仅绑定宿主机 `127.0.0.1:8787`（推荐通过 SSH 隧道或 HTTPS 反向代理访问，启用 HTTPS 时在 `.env` 中设置 `COOKIE_SECURE=1`）。

---

## 日常使用与 CLI 命令

首次启动默认**暂停定时巡检**，建议先在 Web 总控台或 CLI 执行 **Dry-Run 演练**，核对变动明细后再执行正式同步：

```sh
# 演练（只读，不向主站写入任何数据）
docker exec apisync python3 sync.py --config /app/data/config.json --dry-run --upstream s1

# 正式同步
docker exec apisync python3 sync.py --config /app/data/config.json --once --upstream s1

# 强制同步（忽略涨跌与下架比例熔断，仍严格保留底价、隔离与外部冲突校验）
docker exec apisync python3 sync.py --config /app/data/config.json --once --force --upstream s1

# 交互式录入分组 Key（自动模式录入系统令牌时省略 --group）
docker exec -it apisync python3 sync.py --config /app/data/config.json --set-secret --upstream s1 --group default

# 账单对账（仅自动模式上游）
docker exec apisync python3 sync.py --config /app/data/config.json --reconcile --upstream s1

# 受管键级快照回滚
docker exec apisync python3 sync.py --config /app/data/config.json --rollback <SNAPSHOT_ID> --upstream s1

# 从本地文档/表格文件预览并导入外部文档价目源（去掉 --apply 仅预览，加 --merge 合并到现有文档价）
docker exec apisync python3 sync.py --config /app/data/config.json --import-doc --upstream s1 --doc-file /app/data/pricing.md --price-scale 1.0 --apply --merge

# 使用已加密保存的 AI 中转站抓取公开文档、内部复检并开启定时巡检自动跟进
docker exec apisync python3 sync.py --config /app/data/config.json --import-doc --upstream s1 --doc-url https://docs.example.com/pricing --use-ai --apply --auto-sync
```

---

## 本地开发与测试

使用 Python 3.12+ 在虚拟环境中运行：

```sh
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows:     .venv\Scripts\activate
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

测试全部基于内存 Mock 与临时 SQLite 数据库，无需连接真实站点或消耗任何费用。

---

## 免责声明

本工具涉及上游渠道与计价配置自动化写入，强烈建议每次变更配置后先执行 **Dry-Run 演练** 核对差异，并在小流量验收后再开启定时巡检。使用者需自行核实上游结算口径与主站扣费结果。

## License

[MIT](LICENSE) © 2026 Bill
