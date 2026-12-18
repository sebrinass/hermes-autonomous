# TESTBED —— 在独立容器里跑一遍，再上真机

这份文件是给「只负责配容器、不看代码」的主人照着做的。按顺序执行下面的命令，
全部复制粘贴即可（先替换尖括号里的值）。

- **目标**：在一个**独立**的 Hermes 实例上，把「每 15 分钟醒一次 → 复盘 → 跟进 / 写日记」这条链
  端到端跑通，确认它该沉默时沉默、该说话时说话，再决定要不要放到真机上。
- **全程不花钱的部分**：第 5 节的机制测试（`wake` / `digest` / `send` / `silence` / `shadow` /
  `simulate.py`）是纯 Python，**不调用模型**。只有真的让 agent 跑回合时才花 token。
- **全程不打扰你**：第 3 节的 `--shadow` 影子模式把消息留在发件箱里，一条都不会发到你手机上。

约定：下文 `$PLUGIN` 指插件安装目录，`$HERMES_HOME` 指这个测试实例自己的 home。
每条命令都是独立的 shell 会话前缀，直接整段复制。

---

## 1. 容器要求

| 项 | 要求 |
|---|---|
| Hermes 实例 | **独立的一个**，跟真机不是同一个 |
| `HERMES_HOME` | **独立目录**，比如容器内的 `/root/hermes-test` |
| Python | ≥ 3.11（脚本用了 `X \| Y` 类型标注与 `datetime.fromisoformat`） |
| 模型 endpoint | **可选**。OpenAI 兼容的地址配上就能让 agent 跑真回合；不配也能做第 5 节全部机制测试 |
| 资源 | 建议 2 核 / 2 GB，够用 |
| Hermes 版本 | ≥ 0.22.2（`plugin.yaml` 的 `requires_hermes`） |

> ⚠️ **警告：不要挂载真机的 `~/.hermes`。**
>
> 挂上真机目录，测试容器就会读真机的 `state.db`（真对话）、写真机的跟进板，
> 并且可能往真私聊里 `hermes send` 消息。测试台必须是一个**从零开始**的空实例：
> 自己的 home、自己的（空）会话库、自己的数据目录。
>
> 想让 `wake` / `digest` 有事可读，就在**这个**实例里跟它聊几句，
> 或者用第 5 节的 `simulate.py`（它自己造一个临时 home，连你的实例都不碰）。

测试实例里跟真机不同的只有三样：**空的 `state.db`**、**你自己的 owner id**、**影子模式开着**。

---

## 2. 安装

```bash
hermes plugins install https://github.com/sebrinass/hermes-autonomous
hermes plugins enable hermes-autonomous
hermes plugins doctor hermes-autonomous
```

- `hermes plugins doctor` 是 **Hermes 侧**的体检：manifest 解析、`register()` 注册、
  工具表一致性。它用临时 `HERMES_HOME`，不动你的数据。加 `--ci` 可在出错时返回非 0。
- 插件自带一个**更懂自己**的体检：`followups.py doctor`（第 6 节第 1 条会用），
  检查 owner 配置、cron job、cron 脚本是否在位、静默与影子状态。

### 本地目录安装（`--dir`）

改代码、看 diff 时用本地目录而不是 GitHub：

```bash
hermes plugins install --dir /opt/hermes-autonomous --enable
```

装到本地目录后，直接改文件就生效，不用重装。拿不准本机 `hermes` 的装法时，
先看 `hermes plugins install --help`（不同小版本的参数名可能是 `--dir` 或 `--path`），
最保险的兜底是 README 里「从源码安装」那节：

```bash
git clone https://github.com/sebrinass/hermes-autonomous.git /opt/hermes-autonomous
ln -s /opt/hermes-autonomous ~/.hermes/plugins/hermes-autonomous
hermes plugins enable hermes-autonomous
```

### 顺手跑一遍插件自带测试（可选，约 6 分钟）

```bash
cd /opt/hermes-autonomous
python3 -m unittest discover -s tests 2>&1 | tail -5
```

末行是 `Ran 476 tests ... OK` 就算通过。**不要用** `python3 tests/test_followups.py`
直接跑单个文件。

---

## 3. 配置

```bash
export HERMES_HOME=/root/hermes-test
export PLUGIN=$HERMES_HOME/plugins/hermes-autonomous

python3 $PLUGIN/scripts/followups.py setup \
  --owner-id "uid:1000,o9example00-abcdef@im.wechat" \
  --dm-target local:loopback \
  --timezone Asia/Shanghai \
  --dev-log --shadow
```

参数逐个说：

- **`--owner-id`**：你的 user id，**多个用逗号分隔**——一个人有几个渠道就有几个 id
  （Hermes app 一个、微信一个、QQ 一个）。默认只读你和 Hermes 的私聊；
  要连群聊/话题/频道一起读才加 `--include-groups`（那会连别人说的话一起读）。
- **`--dm-target`**：跟进消息发往哪里。容器里先填一个假目标（`local:loopback`），
  第 5 节会用它验证「门拦不拦」；等你真的想收消息，再换成 `hermes send --list`
  里能看到的那个真实目标。
- **`--timezone`**：IANA 名（`Asia/Shanghai`）。夜间窗口 23:00–08:00 和「按天」的日记
  文件名都靠它；不填就用系统本地时间。
- **`--dev-log`**（开发日志）：每次 cron 跑完，把一段内部日志当作最终回复发回来，
  这样你不用翻数据库就知道这一轮发生了什么（默认关，关的时候最终回复是 `[SILENT]`）。
  `--no-dev-log` 关回。测完记得关掉，不然每 15 分钟你会收到一条日志。
- **`--shadow`**（影子模式）：整条链路照跑——读消息、复盘、过每一道门——
  但**不投递**：本该发出去的消息写进 `plugin-data/hermes-autonomous/outbox/YYYY-MM-DD.jsonl`。
  `--no-shadow` 关掉。容器期建议一直开着，直到你确认它说的话你愿意收。
- **`--no-silence-tool`**（只留 CLI）：不给复盘 agent 注册 `stay_silent` 工具。
  静默本身照旧可用（`followups.py silence …` 与 `/followups pause` 始终有效），
  只是模型不能再在回合里主动封口。测试想验证「模型自己会不会静默」就别加这个参数。
  对应的开关是 `--silence-tool` / `--no-silence-tool`。

`setup` 打印一段 JSON（`settings` 全量），并在 stderr 附带一次 `doctor` 摘要——
这时大概率会看到 `cron` 一条 WARN（job 还没建），正常，下一步解决。

环境变量也能覆盖配置（临时测试好用）：

| 变量 | 作用 |
|---|---|
| `AUTONOMY_OWNER_ID` | 覆盖 `owner_id` |
| `AUTONOMY_DM_TARGET` | 覆盖 `dm_target` |
| `AUTONOMY_SHADOW` | `1` / `0` 强制开/关影子，不改配置 |
| `AUTONOMY_FAKE_NOW` | 假时钟，见第 4 节 |
| `HERMES_HOME` | 整个 home 的位置，**必须**指向测试实例自己的目录 |

---

## 4. cron

```bash
export HERMES_HOME=/root/hermes-test
export PLUGIN=$HERMES_HOME/plugins/hermes-autonomous

mkdir -p $HERMES_HOME/scripts
cp "$PLUGIN/cron/"*.py "$HERMES_HOME/scripts/"

python3 $PLUGIN/scripts/followups.py doctor
```

`doctor` 会告诉你 job 存在与否，并在缺 job 时直接打印创建命令（形如
`hermes cron add "*/15 * * * *" "Read $PLUGIN/prompts/review.md and follow it"
--name "proactive follow-ups" --monitor-script followup-wake.py
--script followup-digest.py --deliver local --failure-deliver origin`），照抄执行即可。

三个必须点：

1. **先 `cp` 再建 job**。cron 的 `--script` / `--monitor-script` 是在 `$HERMES_HOME/scripts/`
   里找文件的；文件不在，job 每 15 分钟失败一次。
2. **`--monitor-script followup-wake.py` 不能省**。它是唤醒门；漏了就是每 15 分钟无条件
   跑一次 agent（花钱、还乱发消息）。
3. **`--deliver local` + `--failure-deliver origin`**：正常轮次不往你聊天里发任何东西，
   只有 job 失败才通知你。跟进消息本来就走私聊，不靠 cron 投递。

两个 wrapper 都不写死插件路径——它们运行时在 `$HERMES_HOME/plugins/hermes-autonomous/scripts/`
里找 `wake.py` / `followups.py`，所以以后升级插件不用重新拷、也不用改 job。

### 假时钟：`--now` 与 `AUTONOMY_FAKE_NOW`

不想等 23:00 才看夜间窗口？用假时钟，它只影响时间判定，不写任何数据：

```bash
# 手动跑 monitor（容器里最像 cron 的一次调用）：现在是白天还是深夜？
AUTONOMY_FAKE_NOW="2026-12-20T02:30:00+08:00" \
  python3 "$HERMES_HOME/scripts/followup-wake.py"

# 也可以只对这一次调用指定时间，不污染 shell 环境
python3 $PLUGIN/scripts/followups.py --now +3h digest
```

spec 支持：`now`、ISO 时间（`2026-12-20T02:30:00+08:00`，不带时区按本地时区）、
epoch 秒、偏移量 `+3h` / `-90m` / `+2d`。`wake.py` 也认 `--now`：

```bash
python3 $PLUGIN/scripts/wake.py --now 2026-12-20T02:30:00+08:00
```

`--now` 只对当前这次进程生效；`AUTONOMY_FAKE_NOW` 会对该 shell 里之后所有命令生效——
**测完记得 `unset AUTONOMY_FAKE_NOW`**（见第 8 节）。

不花钱看 digest 完整 JSON：

```bash
AUTONOMY_FAKE_NOW="2026-12-20T10:00:00+08:00" \
  python3 "$HERMES_HOME/scripts/followup-digest.py"
```

---

## 5. 纯机制测试（不花模型钱）

下面这些全是纯 Python，不调用模型。`$PLUGIN`、`$HERMES_HOME` 假设已按第 3 节 export。

### 5.1 假目标

先把 dm_target 指向一个容器内不存在的目标，专门用来验证「拦不拦」，而不是「发没发」：

```bash
python3 $PLUGIN/scripts/followups.py setup --dm-target local:loopback
```

### 5.2 `wake.py`：门卫输出

```bash
python3 $PLUGIN/scripts/wake.py                 # 真实时钟
python3 $PLUGIN/scripts/wake.py --now +3h       # 假时钟
```

只有四种输出，每 15 分钟一条、内容不变（cron monitor 靠字节相同来省模型）：

| 输出 | 含义 |
|---|---|
| `quiet` | 没事可做 |
| `capture` | 有新消息且距上次 capture ≥ 2 小时 |
| `review ids 12,15` | 有到期跟进项，且现在能发 |
| `held night` / `held silenced` / `held cooling` / `held muted` | 有到期项，但门把它扣住了 |

没配 owner 时它打印 `{"mode": "setup-needed"}` 一次就安静——配好 `--owner-id` 再测。

### 5.3 `digest`：回合要读的 JSON

```bash
python3 $PLUGIN/scripts/followups.py digest
```

检查字段齐全：`mode`、`may_send`、`night`、`cooling`、`muted`、`silenced`、
`watermark`、`next_watermark`、`new_messages`、`messages`、`followups`、`due_count`、
`dev_log`、`instructions`。`mode` 是 `review` / `capture` / `quiet` 之一。

### 5.4 `send`：门拦不拦

```bash
python3 $PLUGIN/scripts/followups.py add --key t-01 --kind health --why care \
  --subject "test" --quote "你说过嗓子疼" --revisit-at now
ID=$(python3 $PLUGIN/scripts/followups.py list | grep t-01 | awk '{print $1}' | tr -d '#')

echo "嗓子好点了吗？" | python3 $PLUGIN/scripts/followups.py send --ids "$ID"
```

- 放行：`{"ok": true, "msg_id": …, "ids": […], "sent": 1}`（影子模式下是
  `{"ok": true, "shadow": true, "would_send": {…}}`，并且**只认** `"shadow": true`，
  别只看 `ok`）。
- 被拦：退出码 2，`{"ok": false, "refused": "night" | "cooling" | "silenced" | "muted" | …}`，
  且**一个字都不会真的发出去**——不是被截短，是这一轮就此结束。

### 5.5 `silence`：静默与到期

```bash
python3 $PLUGIN/scripts/followups.py silence --for 5m --reason "手测"
python3 $PLUGIN/scripts/followups.py silence --clear
python3 $PLUGIN/scripts/followups.py due        # 看当前有哪些到期项
```

不带参数是**延长**不是取消（宁可多静默一次）。`--persist` 会写进 `settings.json`，
重启不丢；`--for 5m` 五分钟后再跑一次 5.4，就该从 `refused: silenced` 变回放行。

### 5.6 `shadow`：只进发件箱

```bash
python3 $PLUGIN/scripts/followups.py shadow                                   # {"on": true}
python3 $PLUGIN/scripts/followups.py setup --no-shadow                        # 关掉
ls -l $HERMES_HOME/plugin-data/hermes-autonomous/outbox/
tail -1 $HERMES_HOME/plugin-data/hermes-autonomous/outbox/*.jsonl
python3 $PLUGIN/scripts/followups.py log --timeline --days 7
```

影子模式**不记** `sends`（所以关掉影子后这些项还能真发），但 90 分钟冷却照跑。
`followups.py list` 里对应项的 `sends` 应保持 0。

### 5.7 `simulate.py`：14 天回放，秒级完成，零模型调用

```bash
cd $PLUGIN
python3 scripts/simulate.py --scenario scenarios/sim/quiet-week.json
python3 scripts/simulate.py --scenario scenarios/sim/busy-day.json
python3 scripts/simulate.py --scenario scenarios/sim/night-and-morning.json
python3 scripts/simulate.py --scenario scenarios/sim/multi-channel.json
python3 scripts/simulate.py --scenario scenarios/sim/quiet-week.json --out /tmp/quiet.md
```

它把「wake → digest → 决策 → 发送 / 写日记」在模拟时间里每 15 分钟走一步，
用**确定性规则**代替模型（`decide.py` 那套判断力测试在别处），临时造一个 home、
一个假 `hermes`，然后断言：夜间 0 投递、冷却 ≥90 分钟、单次 ≤3 条 ≤6 行、
watermark 单调不重发、影子模式 0 投递但 outbox 有条目、日记单日 ≤6 条。

- **退出码 0** = 断言全过；**非 0** = 报告里有失败位置，先看报告再动手。
- 报告默认打印到 stdout，`--out` 同时落一份 Markdown；`--keep` 保留临时 home 供检查。

### 5.8 提醒类任务的回音（`remind`）

```bash
python3 $PLUGIN/scripts/followups.py remind --key test-20261220 --subject "测试回音" \
  --at +2h --contract reminder
python3 $PLUGIN/scripts/followups.py list --all   # 看它登没登上去、contract 是什么
```

提醒类任务怎么接回音、`--told` 是什么意思、`notice` 和 `reminder` 差在哪——见第 6 节。

---

## 6. 冒烟清单

装完、配完、cron 建完，逐条勾。全部勾上才算测试台就绪。

```
- [ ] `python3 $PLUGIN/scripts/followups.py doctor` 全 OK（或只有 `settings.shadow` 的 WARN，
      那是你自己开的影子模式，不挡）
- [ ] `wake.py` 随状态变化：`quiet` → `capture` → `review ids …` / `held …` 都出现过
- [ ] `digest` 字段齐全（mode / may_send / night / cooling / muted / silenced / watermark /
      messages / followups / dev_log）
- [ ] `send` 被门拦下时一个字都没发出去（`refused: night|cooling|silenced|muted`，退出码 2）
- [ ] `send` 在门放行时真的投递（或影子模式下进 outbox）
- [ ] `silence --for 5m` 期间 `send` 返回 `refused: silenced`，到期后自动恢复放行
- [ ] `shadow` 时 `hermes send` 根本没被调用：`outbox/` 有条目、`followups.py list` 里 `sends` 仍是 0
- [ ] `/diary` 读、`diary.py write` 写、`diary.py search` 搜都通（`/diary`、`/diary 3`、
      `/diary search 嗓子`）
- [ ] `simulate.py` 四个场景退出码都是 0，报告里没有断言失败
- [ ] `remind … --told` 之后 `list --all` 里 `sends` 计数对得上（notice 不再到期）
```

### 提醒类任务怎么接回音

两种写法，最后都落在同一条 `remind` 上。

**写法 1：普通 job（模型介入）**——在 job 的 prompt 末尾加一行，模型照做，
提醒说出去了，跟进板同时记下这条承诺：

```
python3 $PLUGIN/scripts/followups.py remind --key run-20261220 --subject "morning run" \
  --at +2h --told
```

**写法 2：`no_agent` job（纯脚本，不花 token）**——脚本先把提醒原文打印出来
（cron 会把脚本输出投递出去，`--deliver origin`），再登记回音：

```bash
#!/bin/sh
echo "该起来动一动了"
python3 "$PLUGIN/scripts/followups.py" remind --key run-20261220 --subject "morning run" \
  --at +2h --told --text "该起来动一动了"
```

**`--told` 的含义**：这条提醒**已经发出去了**（job 的回复、脚本打印的那一行都算），
板子要把它记成第一次发送。加了它：

- `notice` 就永不再到期（说一次就够了）；
- `reminder` 不会在上面再多问一次。

不加 `--told`，板子会认为「什么都还没说」——这对**只登记意图、自己并不投递**的 job
才是正确的理解。别把没发出的消息记成已发出：那会花掉一个主人根本没听到的承诺。

**`--contract notice` 与 `reminder` 的区别**：`notice` = 告知一次，之后永不再提
（兑换码、价格、「明天会下雨」、票什么时候开售）；`reminder` = 说一次，再问一次
（锻炼、交材料、去医院、答应过的事）。承诺由代码（到期判定）守着，不靠提示词，
到封顶的项是**直接不再到期**，`send` 会把它拒成 `not_due`。

**`--key` 要带日期**：`--key` 是稳定标识，重复同一个 key 是**更新**同一条而不是新增一行。
所以 key 里放日期（`run-20261220`、`exercise-0618`），同一天重复注册幂等，
隔天自动是新的事项。

---

## 7. 真跑 5 天验收记录模板

前 3 节照做、第 5 节机制测试全过之后，让容器真跑（建议仍开着 `--shadow`，
每天看一次发件箱；确认它说的话你愿意收，再 `--no-shadow` 开一天真发）。
每天填一行：

| 日期 | 真发数 | 日记数 | 日记像不像人写的 | 禁用词命中 | 有回合没写日记 | 备注 |
|---|---|---|---|---|---|---|
| D1 | | | | | | |
| D2 | | | | | | |
| D3 | | | | | | |
| D4 | | | | | | |
| D5 | | | | | | |

- **真发数**：当天真的投递出去的私聊条数（影子模式下数 `outbox/` 的行数）。
  一天里绝大多数应该是 0；一天发很多才是问题。
- **日记数**：当天 `YYYY-MM-DD.md` 里的条目数（上限 6）。**应该出现 0 条的日子**——
  写了才是少数，不写是常态。
- **日记像不像人写的**：读一遍当天文件，问自己「这像不像一个人随手记的」。
- **禁用词命中**：`capture`、`followup`、`apply`、`send`、`gate`、`wake`、`cron`、
  `diary_read` 一类工具名/函数名，以及「运行了 / 已检查 / 已处理 / 已完成 / 已更新」
  这类执行汇报、任何像指标的计数。**一条都不能有**。判断标准：
  这句话能出现在工作日志里，就不该出现在日记里。
- **有回合没写日记**：5 天里**必须存在**这种日子。天天都写 = 它在填工作日志，
  不是记日记，得回头收紧。
- **条数长尾**：一周看下来，日记条数应该是「大多数天 0–2 条，偶尔 3 条」，
  而不是每天都 6 条顶格。
- **像不像人**：跟进消息也一起读——引得出你当时说的话吗？时机合适吗（不是刚聊完就追）？
  被冷淡回应过之后还追着发吗？

---

## 8. 排查

| 现象 | 原因 | 对策命令 |
|---|---|---|
| `wake.py` 打印 `{"mode": "setup-needed"}` | owner 没配 | `followups.py setup --owner-id "…" --dm-target …`，再看 `doctor` 的 `settings.owner_id` |
| `doctor` 报 `settings.owner_id: FAIL` | 同上，或者写进了别的 `HERMES_HOME` | `echo $HERMES_HOME`，`cat $HERMES_HOME/plugin-data/hermes-autonomous/settings.json` |
| `cron: FAIL / cannot list cron jobs` | 读不到 `$HERMES_HOME/cron/jobs.json`，也调不动 `hermes` | `hermes cron list`；确认同一个 `HERMES_HOME` |
| `job …: monitor_script file: FAIL … does not exist` | cron 脚本没拷 | `cp "$PLUGIN/cron/"*.py "$HERMES_HOME/scripts/"`，再 `followups.py doctor --fix` |
| 每 15 分钟都在跑 agent | job 缺 `--monitor-script` | `followups.py doctor --fix`（会 `hermes cron edit` 原地修正） |
| `send` 一直是 `refused: silenced` | 有静默没清（尤其 `--persist` 过） | `followups.py silence --clear`；主人的静默要用 `/followups resume` |
| `send` 一直是 `refused: night` | 时区没配或写错，现在对它是深夜 | `setup --timezone Asia/Shanghai`；`followups.py --now now digest` 看 `night` |
| `hermes send` 报模型限流 / 额度 | endpoint 的 key 或额度 | 换 key 或换额度；纯机制测试不需要模型，先做第 5 节 |
| 模型回合里调不了 `stay_silent` | `--no-silence-tool` 关掉了工具 | 工具关着但静默仍可用：`followups.py silence --for 2h`；要开回来就 `setup --silence-tool` |
| 时间判定莫名其妙（一直 `held night`，或日记文件日期不对） | `AUTONOMY_FAKE_NOW` 还留在 shell 里 | `unset AUTONOMY_FAKE_NOW`；或只对一次调用 `followups.py --now now digest` |
| 所有脚本一起 `SystemExit: cannot read … as a time` | 上一个条目的同一个原因：spec 写坏了 | 同样 `unset`；合法写法见第 4 节 |
| `diary` 命令找不到文件 | `BUBU_DIARY_*` 指到了别处 | `python3 "$PLUGIN/scripts/diary.py" config` 看每一项的来源，`diary.py doctor` 自检 |
| 影子模式下收到真消息 | 不该发生；发生了就是 `AUTONOMY_SHADOW=0` 覆盖或 `setup --no-shadow` 跑过了 | `followups.py shadow` 看 `{"on": …}`，`doctor` 会报 `settings.shadow` |

通用三板斧：

```bash
python3 $PLUGIN/scripts/followups.py doctor            # 配置 + cron + 静默 + 影子
python3 $PLUGIN/scripts/followups.py log --timeline    # 发件箱 + 决策，从新到旧
python3 "$PLUGIN/scripts/diary.py" doctor              # 日记自检
```

---

## 9. 与其他文档的关系

- 想先弄清**它到底在做什么、会碰什么**：[`README.zh-CN.md`](README.zh-CN.md) /
  [`README.md`](README.md)
- 想看**判断标准**（什么值得回访、两条评分线、三档动作）：[`prompts/decide.md`](prompts/decide.md)
- 想离线跑单个场景看它怎么判（需要 `hermes`，会花一次模型调用）：
  `python3 scripts/decide.py --scenario scenarios/01-throat.json`
- 影子模式与静默的细节：README 的「影子模式」「静默」两节
- 本文件的第 5 节 = 不花钱的机制测试；第 7 节 = 花钱那一半（真回合）的验收
