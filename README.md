# 离线 DeFi 借贷池（Flask + SQLite）

一个纯内网运行的借贷池记账网页：运营员按贷款号登记核销，池内各户按核销时持份比例分摊损失；
支持按当前份额净值申购/赎回整数金额、按贷款号+流水号登记分次回款、各户按原损失占比领回。
全部份额、净值、比例使用 Python `Fraction` 精确分数存储与运算，金额一律整数，SQLite 留账。

## 一、实现内容

### 业务规则落地

| 需求 | 实现位置与做法 |
| --- | --- |
| 按贷款号核销，每笔仅一次，正整数且严格小于池净资产，入账即扣 NAV | `app/services.py::writeoff`，`loans.loan_no` 主键 + 金额校验，更新 `pool_state.nav` |
| 按核销时持份比例分摊；先向下取整，差额按余数从大到小各补一单位，同余数按户号升序 | `app/services.py::_allocate`，排序键 `(-remainder, account_id)`；分摊快照写入 `loss_allocations`（含当时比例） |
| 旧案待回款时可核销别笔、可按当前份额净值申赎整数金额 | 核销/回款/申赎互相独立；`subscribe`/`redeem` 用当前 NAV/总份额的精确分数定价 |
| 份额精确分数；空池每单位资产换一份 | `app/fractions.py`，分数以 `n/d` 文本入库；空池（总份额为 0）申购 1 资产 = 1 份 |
| 按贷款号+流水号登记正整数回款；追回款单独入账，不计入池净值 | `add_recovery` 入 `recoveries` 表，NAV 完全不动；页面单列“追回款代管余额” |
| 可领 = floor(本案累计回款 × 原损失占比) − 已领，尾差留案 | `entitlement`；占比直接用 `loss/writeoff_amount` 快照分数 |
| 退池照领，新份额不分旧款 | 领款资格只认 `loss_allocations` 快照，与当前份额无关；新户不在表中即拒 |
| 同流水重送只入一次；改内容或累计超核销额则退回，账面照旧 | `(loan_no, serial_no)` 唯一约束；同金额重送幂等返回提示，改金额/超额抛错回滚；拒单写 `ledger(kind='reject')` |
| SQLite 留账，网页可查净值、应领额并领款 | 全量事件写 `ledger`（含拒单）；单页看板展示 NAV、份额净值、每户应领、回款与流水 |

### 数据模型（`app/db.py`）

- `pool_state`：单行，池净资产（整数）+ 总份额（分数文本）
- `accounts` / `share_ledger`：户号（自增，户号即升序 tie-break 键）与份额变动流水
- `loans` / `loss_allocations`：核销案件与分摊快照（损失整数 + 当时比例分数）
- `recoveries`：回款流水，`(loan_no, serial_no)` 唯一
- `claims`：每案每户一条累计领款（UPSERT）
- `ledger`：统一事件流水，`kind` 含 subscribe/redeem/writeoff/recovery/claim/**reject**

### 并发与事务

所有写操作经进程内 `threading.RLock` 串行化，并在 SQLite 上开 `BEGIN IMMEDIATE`；
任一校验失败即 rollback，账面不变，仅额外提交一条 reject 流水。WAL 模式 + 外键约束。

### 页面（`app/templates/index.html`，无前端依赖）

单页看板：池况卡片（NAV、总份额、每份额净值、代管追回款）、申购、账户份额与赎回、
核销表单、案件分摊与每户应领/领款（含“一键领全部可领”）、回款登记、全量留账、样例重置。
写操作全部 POST + Post/Redirect/Get，失败原因经 flash 展示。

### 内置合成样例（`app/sample.py`，空库启动自动播种）

1. Alice/Bob/Carol 各申购 100 → 各 100 份，NAV=300
2. `L-1001` 核销 100：各 1/3，floor 33×3，同余数按户号升序补 → **34/33/33**，NAV=200
3. `L-1002` 核销 50：→ **17/17/16**，NAV=150，每份额净值 1/2
4. `L-1001` 回款 `R-001`=20（代管，不入净值）：每户 floor(20/3)=6 可领，尾差 2 留案

## 二、启动方式

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

SQLite 库落在命名卷 `pool-data`（容器内 `/data/pool.db`），重启不丢账。

### 本地直接运行

```bash
pip install -r requirements.txt
python wsgi.py            # 默认在当前目录生成 pool.db
DEFI_DB=/path/to/pool.db python wsgi.py
```

## 三、实测结果

环境无 Docker 守护进程，已用本机 Python 3.11 + Flask 3.1.3 实测（Dockerfile/Compose 配置已交付，
可在有 Docker 的环境直接 `up --build`）。

### 自动化核对：`python3 tests/run_tests.py` → **67 项断言全部通过**

覆盖：

1. 样例初始账（NAV=150、总份额 300、净值 1/2、首次应领 6/户）
2. **分次回款之间的申赎（指定场景）**：回款间隙 Dave 按净值 1/2 申购 100 得 200 份、
   Alice 赎回 50 注销 100 份，申赎前后净值恒为 1/2，NAV 与总份额同步精确变动
3. 退池照领（Alice 份额清零仍领到 6）、新户 Dave 领旧款被拒、重复领款被拒（尾差留案）
4. 第二次回款 40 后应领重算（Alice 14、Bob/Carol 各 19），代管余额 54，NAV 不受回款影响
5. 回款幂等/退回：同流水同金额重送不二次入账；改金额退回；累计超核销额退回；
   恰好等于核销额可入账；未核销案件回款被拒
6. 核销：重复核销、非正整数、金额 ≥ NAV 全部拒绝；正常核销立即扣 NAV
7. 分摊排序：等额三户 100 → 34/33/33、50 → 17/17/16（同余数户号升序）；
   不等份场景余数大者优先（2/3/5）
8. 一键领取清零、各案已领合计 ≤ 累计回款（尾差守恒）
9. 赎回超上限/非正整数/不存在户拒绝
10. 空池 1 资产 = 1 份、空池净值 1
11. HTTP 冒烟：首页 200、PRG 302、超额回款拒单且 `ledger` 留 reject 明细、
    重送幂等提示、申购、重置回样例 NAV=150

### 真实 HTTP 冒烟（curl + 实跑服务 + 直查 SQLite）

- 302 PRG 跳转正常；非法核销返回“已拒单并留账”，`ledger` 中可查到对应 reject 行
- 同流水重送前后 `recoveries` 行数不变（幂等）
- 账户净值上限赎回成功（户1 赎回 4，注销 100 份，NAV 20→16、总份额 500→400）
- 页面同时展示精确分数（如 `1/2`）与近似小数，小数仅作展示

## 四、余项与边界说明

1. **未做登录鉴权**：定位为离线内网运营工具，所有写操作无身份校验；如需多角色可在反代或 Flask 层加认证。
2. **内置为 Flask 开发服务器**（单进程、线程内 RLock 串行写）；高并发部署建议换 gunicorn 单实例 + 多线程，
   不要多 worker 多进程（进程锁会失效，需改用 SQLite  busy_timeout/写事务兜底）。
3. **赎回取整**：只接受整数金额，可赎上限为账户净值向下取整；全户赎清后理论上可能留下不足 1 的
   资产/份额零头，属整数记账的固有尾差。
4. **领款尾差**：`floor` 产生的尾差永久留在案件代管账，只有后续回款让累计额跨过下一个整数门槛时才会释放。
5. **无定时任务/外部数据源**：完全离线，所有数据来自页面登记；时间戳取 SQLite `datetime('now')`（UTC）。
6. 环境限制：当前沙箱无 Docker，Compose 文件仅做 YAML/结构自检，未实际构建镜像。
