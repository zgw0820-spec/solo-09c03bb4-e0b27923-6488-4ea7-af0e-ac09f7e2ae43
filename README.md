# QinQ 双线共用上联演练台

两台客户专线的流量共用一个 802.1ad 上联，内层 802.1Q VLAN **允许重号**。
网管页面可以给接入口改绑“内层 VLAN → 外层 VLAN”组合，从接入口或上联注入
十六进制以太帧，立即看到**出口、输出帧或丢弃原因**。

- 上行（接入口 → 上联）：压入 802.1ad 外层 S-VID，内层保留客户 802.1Q C-VID
- 下行（上联 → 接入口）：凭 **双标签 (S-VID, C-VID)** 选出接入口，剥掉外层
- 内层 VLAN 重号靠“组合”区分：`(100,10)` 与 `(200,10)` 是两条不同的专线
- 另有 **CCM 演练**：按毫秒推进的虚拟时钟，区分本端断流与远端通报（见下文）

## 运行（Docker Compose）

```bash
docker compose up --build        # 打开 http://localhost:8000
```

可选环境变量：

| 变量 | 默认 | 含义 |
| --- | --- | --- |
| `QINQ_PORT` | `8000` | 宿主机映射端口 |
| `QINQ_RETENTION_SECONDS` | `30` | 换绑后旧组合的默认保留期（秒） |

不用 Docker 也可以直接跑（Python 3.11+）：

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 页面怎么用

1. 左上拓扑点击接入口 → 表单自动填入当前组合（示例已预置 `P1=(100,10)`、`P2=(200,10)`，
   两条专线内层 VLAN 都是 10）。
2. “网管操作”里改 S-VID / C-VID / 保留期后提交。改绑后：
   - 上行**立刻**用新组合；
   - 旧组合进入保留期，显示为紫色 `保留 (S,C) 12s` 标签，期间旧组合的下行仍回原端口；
   - 保留期到点未重新分配 → 带该组合的下行帧丢弃，原因 `OLD_PAIR_EXPIRED`。
   - 紫色标签可点击，或点“提前取回旧组合”，原端口可提前收回该组合；**原定期限作废**，
     之后照常收发。
3. “帧注入”：入口选 `uplink` 走上联（下行），选接入口走上行。可用预设按钮生成
   上行客户帧 / 下行双标签帧 / 缺标签帧，也可以直接粘贴任意十六进制。
4. 其他端口申请**正在使用或保留中**的组合时，返回 `409 pair_conflict`，
   申请端拒绝改绑、维持原转发（事件里记 `conflict`）。

## 转发与保留模型的要点

- 绑定键是 `(svid, cvid)` 组合，一个组合同一时刻只属于一个端口（active 或 retained）。
- 上行校验：接入口帧可无标签（按绑定补内层）或带 802.1Q 标签且 C-VID 必须等于绑定值，
  否则 `CVID_MISMATCH`（不静默改写客户标签）。
- 下行校验：必须 802.1ad + 802.1Q 双标签，外层 TPID 必须是 `0x88a8`，否则
  `BAD_OUTER_TPID` / `MISSING_QINQ_TAGS`。
- 到期判定用单调时钟，每次操作前惰性清扫，也可以调 `POST /api/sweep` 主动清扫。
- 取回（reclaim）会取消该组合的保留期限；被它挤下去的当前组合按默认保留期继续下行排空。

## CCM 演练

页面下半部的“CCM 演练”给一个接入口和上联端的双标签之间加上以太网 CFM 连通性检测
（CCM），用来区分**本端断流**和**远端通报**：

1. 选一个**已绑定**的接入口，填写上联端收 / 发所用的**双标签 (S-VID, C-VID)**。
   点“开测”时会把该口**当前绑定**和它仍在保留的**旧组合剩余保留时间**一起拍照。
2. 两端从演练第 **1 秒**起，每秒各按 QinQ 规则试发一个 CCM（时间点 1000/2000/… ms）：
   - 下行：上联端用所填双标签发帧，只有落到所选接入口（当前绑定或仍保留的旧组合）
     才算收到；
   - 上行：接入口的 CCM 按快照里的当前绑定压上外层 S-VID，只有结果等于上联端所填
     双标签才算收到。
3. 每个方向可单独**断开 / 恢复**，操作在按下瞬间生效（不消耗演练时间）。
4. 用 `+100ms / +500ms / +1s / +3.5s` 或“快进 N ms”按毫秒推进演练时钟（单次上限 1 小时）。
   内部按虚拟时间排序处理发送、收包、超时、旧组合到期，**快进与逐步推进结果一致**。

告警模型：

- **本端断流（LOC）**：自开测或上次收到有效 CCM 起满 **3.5 秒**没有收到有效帧即置位；
  收到有效 CCM 立即清除。
- **CCM 的 RDI 位**取本端**发帧那一刻**的断流状态。同刻两端互发时，两个 RDI 都在
  收包**之前**拍快照（“同刻互发以收包前为准”）。
- **远端通报**只由**收到的有效 CCM**里的 RDI 更新；没收到 CCM 时保持上次的值。
- 保留期满的旧组合按演练时钟到期（`now >= 到期时刻` 即到期），此后带该组合的下行
  CCM 丢弃，原因 `OLD_PAIR_EXPIRED`。
- 演练有**独立的状态、虚拟时钟和事件记录**（`/api/ccm/events`），普通帧注入、
  交换机事件日志与实时时钟完全不受影响。

页面上“CCM 事件”列出收发、通断、丢弃与到期；“告警变化时刻”按演练时间列出两端
本端断流 / 远端通报的置位与清除。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/state` | 端口、绑定、保留剩余时间 |
| POST | `/api/bind` | `{port, svid, cvid, retention_seconds?, keep_old?}` |
| POST | `/api/reclaim` | `{port, svid?, cvid?}` 提前取回保留组合 |
| POST | `/api/release` | `{port, svid, cvid}` 提前释放保留（不进服务） |
| POST | `/api/unbind` | `{port, release_retention?}` |
| POST | `/api/forward` | `{ingress, frame}`，`ingress` 为 `uplink` 或端口名 |
| POST | `/api/retention` | `{seconds}` 设置默认保留期 |
| POST | `/api/sweep` | 主动清扫到期保留 |
| POST | `/api/reset` | 重置演练（同时停止 CCM 演练） |
| GET | `/api/events?limit=N` | 最近事件（bind/rebind/reclaim/conflict/drop/…） |
| GET | `/api/ccm` | CCM 演练状态、两端告警、保留剩余、告警与事件 |
| POST | `/api/ccm/start` | `{port, svid, cvid}` 开测，快照当前绑定与旧组合剩余保留 |
| POST | `/api/ccm/advance` | `{ms}` 推进演练时钟（虚拟毫秒） |
| POST | `/api/ccm/link` | `{direction, up}`，`direction` 为 `uplink` / `downlink` |
| GET | `/api/ccm/events?limit=N` | CCM 演练的独立事件记录 |
| POST | `/api/ccm/stop` | 停止 CCM 演练 |

## 测试

```bash
python3 -m pytest tests/ -q          # 79 项单元 + HTTP 测试（含 CCM 引擎与接口）
python3 scripts/drill.py --base http://127.0.0.1:8000       # 对运行中的服务做 27 项端到端演练
python3 scripts/ccm_drill.py --base http://127.0.0.1:8000   # CCM 专项 34 项端到端演练
```

`scripts/drill.py` 覆盖：内层重号、上行压标签、下行选口剥标签、换绑立即生效、
旧组合保留期内下行、冲突拒绝且原转发不变、到期丢弃、到期后可重新分配、
提前取回后原期限作废、事件计数。

`scripts/ccm_drill.py` 覆盖：健康时无告警、仅断下行时的本端断流与远端 RDI、
仅断上行时反向表现、恢复后清除、旧组合按演练时钟到期并报 `OLD_PAIR_EXPIRED`、
快进与逐步推进一致、CCM 演练不影响普通帧注入与交换机事件日志。
