# 双网段 dnsmasq 租约驱动的权威 DNS 与地址池短缺监测

两套 DHCP（dnsmasq，两个独立网段）各自导出**全量 IPv4 租约文件**，由 FastAPI
接收、校验后落盘；独立的 UDP 权威 DNS 进程（dnslib）轮询同一数据卷，热加载
后对内网域 `intranet.local`（可配置）提供：

- A 查询：`主机名.内网域` → 租约 IPv4 地址；
- PTR 查询：两段地址的 `in-addr.arpa` 反查 → 主机名 FQDN；
- 区域顶点的 SOA/NS；其余名称/类型返回权威 NXDOMAIN（不提供递归）。

同时，API 按段核算**动态地址范围的空闲地址数**并记录**短缺事件**，供集中装机
值班员随时查询当前余量与最近十次短缺的起止时间。

## 地址池与短缺语义（对应需求）

| 需求 | 实现 |
| --- | --- |
| 两段分别配置动态范围与空闲下限 | 每段 `SEGn_RANGE`（含起止的 IP 区间，必须在 CIDR 内）与 `SEGn_FREE_MIN` |
| 按最近成功导入的快照核算 | 只以通过整文件校验、已落盘的最新快照为准；导入失败沿用旧快照继续计时 |
| 范围内有效租约都占地址，无主机名也算 | `空闲 = 范围地址数 − 范围内有效租约数`，到期租约不占地址，`*` 无主机名租约同样占地址 |
| 首次导入前显示未知 | `free_addresses` 返回 `null`，`imported=false`，无短缺历史 |
| 低于下限开始计时，达到下限结束 | 空闲 `< free_min` 开始短缺；空闲 `>= free_min`（即回到下限）结束 |
| 续租后仍短缺，沿用原起点 | 新快照仍短缺时保留活动事件的 `started_at`，不另开新事件 |
| 租约到期使空闲达到下限，按实际达线时刻结束 | 查询/导入时按到期时间戳逐点重放，事件在真实到期秒结束，而非下次导入时刻 |
| 服务停过也保留结束时间 | 每段状态持久化到 `pool-<seg>.json`（原子写），重启后从快照重建并继续 |
| 导入期间照常查询，快照与状态一起生效 | 每段一把锁，租约快照文件与短缺状态文件在同一临界区替换；并发查询只读到完整旧态或完整新态 |
| 返回空闲数与最近十次短缺（含未恢复的一次） | `GET /segments/{seg}/pool`，`shortages` 最多 10 条，按时间升序，未恢复事件 `ended_at=null` 且在末尾 |

## DNS 语义约定（对应原始需求）

| 需求 | 实现 |
| --- | --- |
| 两个网段同时导入、各自只替换本段文件 | `PUT /segments/{seg1\|seg2}/leases`，每段一个快照文件 `leases-<seg>.json`，原子 `tmp+rename`，互不影响 |
| 导入期间照常应答 | DNS 持有不可变视图，整视图原子切换；写入为原子替换，并发查询永远读到完整旧视图或完整新视图 |
| 文件有误沿用本段上一份 | 整文件全量校验（任一行非法即 HTTP 400），校验通过前不写盘，旧快照继续服务 |
| 同一主机名多笔有效租约 | 暂停该名的 A 查询，同时暂停涉及的全部地址的 PTR 查询（NXDOMAIN） |
| 租约到期自动停止供出旧绑定 | 每次重建视图时过滤到期租约，无需新文件；只剩一笔有效租约时自动恢复正/反查 |
| TTL 不超过租约剩余秒数 | 每条记录 `TTL = min(租约剩余秒数, DNS_TTL_MAX)`；`expiry=0` 的静态/BOOTP 租约不过期，取 `DNS_TTL_MAX` |
| 无主机名租约（dnsmasq `*`） | 不参与 A，也不产生 PTR；但在地址池核算中仍占用一个动态地址 |

## 目录结构

```
app/
  config.py      环境变量配置与网段校验（两网段不得重叠）、每段动态范围与空闲下限
  leases.py      dnsmasq 租约文件解析/整文件校验
  storage.py     每段快照的原子持久化与按 mtime 热加载
  pool.py        空闲核算、短缺状态机（到期重放/续租沿用起点）与 pool-<seg>.json 持久化
  resolver.py    不可变 DNS 视图：到期过滤、重名挂起、TTL 计算
  dns_server.py  dnslib 权威 UDP 服务 + 轮询线程
  api.py         FastAPI 接收端与地址池查询端点
  run_api.py / run_dns.py  进程入口
  dig.py         容器内迷你 dig（不依赖 bind-utils）
tests/           pytest（解析、视图、存储、API、短缺状态机、真实 UDP 端到端、并发导入）
samples/         试跑样例（scripts/make_samples.py 按当前时间生成）
scripts/         trial.sh DNS 试跑、trial_pool.sh 地址池/短缺试跑、run_local.sh、make_samples.py
Dockerfile, docker-compose.yml, requirements.txt, .env.example
```

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 存活检查 |
| GET | `/segments` | 两段的网段、租约数、有效/到期数（含每段 `pool` 摘要） |
| GET | `/segments/{seg}` | 单段状态 |
| GET | `/segments/{seg}/pool` | 动态范围空闲数、是否短缺、最近十次短缺起止时间 |
| PUT | `/segments/{seg}/leases` | 上传**全量** dnsmasq 租约文本（`text/plain`），整文件替换本段 |
| GET | `/segments/{seg}/leases` | 查看本段当前快照（含剩余秒数） |

### 地址池响应示例

首次导入前（未知）：

```json
{
  "segment": "seg1",
  "imported": false,
  "range_start": "10.10.1.100",
  "range_end": "10.10.1.200",
  "range_size": 101,
  "free_min": 10,
  "free_addresses": null,
  "shortage": false,
  "shortages": []
}
```

已导入且发生过短缺（最后一条 `ended_at` 为 `null` 表示尚未恢复）：

```json
{
  "segment": "seg1",
  "imported": true,
  "range_start": "10.10.1.100",
  "range_end": "10.10.1.200",
  "range_size": 101,
  "free_min": 10,
  "free_addresses": 3,
  "active_leases_in_range": 98,
  "shortage": false,
  "shortages": [
    {"started_at": 1767225600.2, "ended_at": 1767225900.0},
    {"started_at": 1767230000.5, "ended_at": null}
  ]
}
```

租约行格式（dnsmasq 原生，4 或 5 字段均可，`#` 注释与空行忽略）：

```
<到期 epoch> <MAC> <IPv4> <主机名|*> <client-id|*>
```

非法情形（字段数错误、到期时间非数字/负数、MAC/IP/主机名格式错、IPv6、
地址不属于本段、段内 IP 重复）都会返回 `400` 并保留上一份快照。

## Docker Compose 启动

```bash
cp .env.example .env          # 按需修改网段/域名/TTL
docker compose up -d --build
docker compose ps
# API  -> http://127.0.0.1:8080
# DNS  -> 127.0.0.1:5353/udp（宿主 53 常被占用；生产可改为 "53:53/udp"）
```

两容器共享命名卷 `lease-data`（挂载到 `/data`）：API 只写、DNS 只读+轮询。

## 试跑样例

```bash
# 方式 A：compose
docker compose up -d --build
./scripts/trial.sh        # DNS 正反查、TTL、重名挂起、到期消失、坏文件拒绝
./scripts/trial_pool.sh   # 地址池：未知 -> 短缺 -> 续租沿用起点 -> 到期按实际时刻结束

# 方式 B：无 Docker（本机有 fastapi/uvicorn/dnslib）
VENV_PY=/path/to/venv/bin/python DNS_LISTEN_PORT=5354 bash scripts/run_local.sh
USE_COMPOSE=0 DNS_PORT=5354 PY=/path/to/venv/bin/python bash scripts/trial.sh
API_BASE=http://127.0.0.1:8080 bash scripts/trial_pool.sh
```

`trial_pool.sh` 覆盖：导入前 `free_addresses=null` → 100 笔租约占满（无主机名
租约同样占地址）触发短缺 → 续租后起点不变 → 坏文件 400 且计时不变 → 两笔短租约
到期后空闲回到下限、事件按到期秒结束 → 未导入的另一段始终显示未知。

手动查询：

```bash
curl -s http://127.0.0.1:8080/segments/seg1/pool | python3 -m json.tool
python -m app.dig @127.0.0.1 -p 5353 -t A   bench-1.intranet.local
python -m app.dig @127.0.0.1 -p 5353 -t PTR 21.1.10.10.in-addr.arpa
curl -X PUT --data-binary @samples/seg1.leases \
  http://127.0.0.1:8080/segments/seg1/leases
```

## 配置项（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `SEG1_CIDR` / `SEG2_CIDR` | 必填 | 两网段，IPv4 且不得重叠 |
| `SEG1_RANGE` / `SEG2_RANGE` | 该 CIDR 的可用主机范围 | 动态地址范围 `起-止`，必须位于对应 CIDR 内 |
| `SEG1_FREE_MIN` / `SEG2_FREE_MIN` | `10` | 空闲地址下限；低于它开始短缺，回到它结束 |
| `DNS_DOMAIN` | `intranet.local` | 单一内网域 |
| `DNS_TTL_MAX` | `300` | TTL 上限秒数，实际 TTL 不超过租约剩余时间 |
| `DNS_POLL_INTERVAL` | `0.5` | DNS 进程轮询数据卷间隔（秒） |
| `DNS_DATA_DIR` | `/data` | 快照目录（compose 中为共享卷） |
| `DNS_LISTEN_HOST/PORT` | `0.0.0.0:53` | DNS 监听 |
| `API_LISTEN_HOST/PORT` | `0.0.0.0:8080` | API 监听 |

## 运行测试

```bash
pip install -r requirements.txt pytest
python -m pytest tests/ -q
```
