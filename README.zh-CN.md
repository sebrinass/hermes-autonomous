# hermes-autonomous

**你的 agent 应该记得回来看你。**

大多数助手只会等：你问，它答，对话结束——于是你周二提过的事（你病了、你明天要见人、你刚买了个东西）再也不会被想起来。

`hermes-autonomous` 是给 [Hermes Agent](https://hermes-agent.nousresearch.com) 的主动性层：它会安静地读你们的对话，找出「过一阵子回来看一眼会让人有用、或者觉得被记得」的事，然后在合适的时候回来——有时带一条实用信息（天气、价格、截止日），有时只是问一句「喉咙好点没」。

它不是日报，不是任务清单，也不需要你配置「它该盯什么」。

[English README](README.md)

> 这是 [`xiaok/hermes-autonomous`](https://github.com/xiaok/hermes-autonomous) 的
> [`sebrinass` fork](https://github.com/sebrinass/hermes-autonomous)，我们自己维护。插件名和 MIT 许可保持不变。

---

## 安装

你不用装任何东西，直接跟你的 agent 说：

> 帮我装插件 `sebrinass/hermes-autonomous` 并启用，配好当前这个会话，然后建好复盘的定时任务。

它会自己完成安装、写本地配置、拷 cron 脚本、建好任务。仓库里不存任何身份信息——你的 id 只落在本机的
`~/.hermes/plugin-data/hermes-autonomous/settings.json`（权限 0600）。

<details>
<summary>手动安装 —— 五条命令（agent 搞不定时再用）</summary>

```bash
hermes plugins install sebrinass/hermes-autonomous --enable
PLUGIN=~/.hermes/plugins/hermes-autonomous
python3 $PLUGIN/scripts/followups.py setup --owner-id <id[,id2,...]> --dm-target telegram:<chat_id>
cp $PLUGIN/cron/*.py ~/.hermes/scripts/
hermes cron create "*/15 * * * *" "Read $PLUGIN/prompts/review.md and follow it" \
  --name "proactive follow-ups" --monitor-script followup-wake.py \
  --script followup-digest.py --deliver local --failure-deliver origin
```

- **`--monitor-script` 是必需的。** 它是唤醒门；漏了它，就是每 15 分钟无条件跑一次 agent。
- **`--deliver local`** 让正常 run 不往聊天里发任何东西，只有 job 失败才通知你（`--failure-deliver origin`）。
  跟进消息本来就通过 `hermes send` 走私聊发给你。
- 可选调试开关：`followups.py setup --dev-log` 让每次 run 回一段开发日志（默认关；`--no-dev-log` 关掉）。

不知道自己的 id？找 [@userinfobot](https://t.me/userinfobot)，或者直接问 Hermes——它知道当前会话的 id。

</details>

<details>
<summary>从源码安装（开发用）</summary>

```bash
git clone https://github.com/xiaok/hermes-autonomous.git ~/opt/hermes-autonomous
ln -s ~/opt/hermes-autonomous ~/.hermes/plugins/hermes-autonomous
hermes plugins enable hermes-autonomous
python3 ~/opt/hermes-autonomous/scripts/followups.py setup --owner-id … --dm-target …
```

</details>

### 升级

```bash
hermes plugins update hermes-autonomous
PLUGIN=~/.hermes/plugins/hermes-autonomous
python3 $PLUGIN/scripts/followups.py doctor --fix
```

老版本建的 job 可能缺 `--monitor-script`（于是每 15 分钟无条件跑一次 agent），或者用了 `--deliver origin`（每次 run 的最终回复都会投到聊天里）。`doctor --fix` 会用 `hermes cron edit` 原地修正，不删除、不重建 job；一个 job 都没有时，它会打印创建命令。不带 `--fix` 只检查、不改动。

---

## 它到底在做什么

```
每 15 分钟   一条纯脚本问「现在值得叫醒吗」                    ~0 token
值得         读最近几小时对话、更新跟进表
             查天气 / 价格 / 页面 / 日历
             判断：静默 · 做完再报 · 先问
             最多一条消息，最多三项
```

开口之前必须同时满足四条：

| 闸门 | 规则 |
|---|---|
| 到期 | 这件事**现在**值得回看，不是固定早上九点的摘要 |
| 变化 | 跟上次讨论相比有新信息；重复不算跟进 |
| 有据 | 引得出你当时的原话；没原话不发 |
| 配额 | 每条消息 ≤3 项、≤6 行，90 分钟冷却，23:00–08:00 静默 |

前三条是 agent 按规则做的判断；最后一条由代码强制：所有私聊都只经 `followups.py send` 发出，它在夜间、冷却期内、超过 3 项或超过 6 行时直接拒绝。被拒绝时消息不会发出、也不会被截短——这一轮就此结束、不发消息。冷却也意味着每次唤醒最多一条。

它不会变成噪音的核心原因：**你的反应会被回写**。每次复盘开始时，agent 先把你对最近 48 小时内发出的跟进点的反应记成 outcome（`accepted` / `ignored` / `annoyed` / `useless`）。30 天内，已发出的跟进点里同一类别（`care` / `utility` / `risk` / `curiosity`）出现 1 次 `annoyed` 或 3 次 `ignored`，整个类别就被静音：它到期的跟进点不再唤醒复盘，digest 里标成 held，`send` 也会拒绝。静音的前提是这些 outcome 被记录下来；`followups.py why` 可以看到哪些类别被静音。

## 两种价值（大多数助手漏掉的那一半）

- **实用** —— 明天要见人，这里是天气和出门时间。
- **关心** —— 你说过喉咙疼，两天后问一句「好点没」。零行动价值，却可能是最重要的一条消息。

所以判断跑两条独立的评分线：只按「可不可行动」打分，会把所有关心类消息悄悄删掉。

## 为什么是这个形状

这些产品的尸检报告我们已经替你读完了：ChatGPT Pulse 上线九个月后下线，它自己的说明里就承认「你可能收到一个已经完成项目的建议」，而且第一版没有总开关。死掉的主动式助手都死于同一组原因：固定日程、不回写完成状态、把配置成本丢给用户。

这个实现绑事件、回写每一次结果、只向你要一个「是/否」。完整拆解和研究数据（最好的模型判断「该不该开口」也只有约 66% F1、35–48% precision）见 [`docs/RESEARCH.md`](docs/RESEARCH.md) 与 [`docs/teardown.md`](docs/teardown.md)。

## 判断是怎么做的

- [`prompts/decide.md`](prompts/decide.md) —— 规则唯一来源：什么值得回访、两条评分线、三档动作。
- [`scripts/decide.py`](scripts/decide.py) —— 离线跑任意场景，看它到底怎么判：
  `python3 scripts/decide.py --scenario scenarios/01-throat.json`
- [`docs/DECIDER.md`](docs/DECIDER.md) —— 输入、闸门、输出结构。

`scenarios/` 里的对话都是虚构示例，不对应任何真实用户。

## 你的数据

- 只读属于**你的 user id** 的会话。一个人可以在不同渠道有多个 id（app、微信、QQ……）——用逗号分隔传给 `followups.py setup --owner-id id1,id2` 或 `AUTONOMY_OWNER_ID`。默认只读你和 Hermes 的私聊：你发的消息加 Hermes 的回复。群聊、**话题（thread）**、**论坛话题（forum）**和**频道（channel）**默认不读——Hermes 把 Discord/Slack 的话题会话记成 `chat_type='thread'`、Telegram 论坛群的话题记成 `chat_type='forum'`，频道记成 `chat_type='channel'`，它们和群聊一样可能有多人发言（Telegram 私聊里的话题仍按 `dm` 记录）；`followups.py setup --include-groups` 打开后，群聊、话题、论坛话题与频道会话会整段读入——包括其他人说的话。
- 状态存在 `~/.hermes/plugin-data/hermes-autonomous/`（SQLite + 配置，权限 0600），不进仓库。
- 仓库里**没有**任何 id、名字、聊天记录或个人场景——都在本地配置。

## 日记（Diary）

每次 cron 唤醒，在正事（复盘、回写、发消息）做完之后，会读一遍 `prompts/diary.md`（已作为 §5.5
写进复盘提示词）并照做。有真事、或者自己想明白了什么才写；绝大多数回合不写。写日记是私事，不会改变
是否/如何发私聊，也不会在私聊或最终回复里提起。

- **数据在哪**：默认 `~/.hermes/bubu-diary/diary/YYYY-MM-DD.md`（一天一个 append-only 的
  markdown 文件，单日上限 6 条）。可用 `BUBU_DIARY_HOME` / `BUBU_DIARY_DIR` 等环境变量改；
  `python3 "$PLUGIN/scripts/diary.py" config` 会列出全部配置项及来源。数据不在插件目录里，插件更新碰不到它。
- **命令**：`/diary`（今天）、`/diary 3`（最近 3 天，自动夹在 1–30）、`/diary search 词`。和 `/followups` 一样仅 owner 可用。
- **工具**：`diary_read` / `diary_write` / `diary_search`，工具集 `bubu_diary`。cron 上默认关闭，
  需要时用 `hermes tools enable bubu_diary --platform cron` 打开（可选——不开也能用终端直接跑
  `"$PLUGIN/scripts/diary.py"`，prompt 两种方式都写了）。
- **回看**：`python3 "$PLUGIN/scripts/diary.py" doctor` / `read`。
- **它不是记忆**：日记是 agent 自己的本子，不回灌 hindsight，也不被当成关于你的已确认事实。

## 静默（Silence）

不发本来就是默认；静默是「这个默认维持一段时间」。静默期间**任何**主动私聊都发不出去——所有发送出口走同一道门——
而消息照常收下、跟进板照常更新、watermark 照常推进、日记照常写。

- **模型侧**：刚发过一条被冷淡回应、你明显在忙、气氛不对，或者它自己拿不准时调用
  `python3 "$PLUGIN/scripts/followups.py" silence --reason "…" --for 2h`，或者用 `stay_silent` 工具。
  默认 30 分钟，没有上限；不带参数调用是**延长**而不是取消（宁可多静默一次）。
- **主人侧**：聊天里 `/followups pause 2h` 与 `/followups resume`。主人的静默优先级高于模型的，
  而且模型**清不掉**主人的静默——只有 resume 能解除。
- **门的顺序**：夜间 > 静默 > 90 分钟冷却 > 被禁用的类别。`doctor` 会报当前静默到几点、谁设的。
- **审计**：每次变更都 append 进跟进表的 log，`/followups log` 可以回答「它那时候为什么没说话」。
  `followups.py setup --no-silence-tool` 只关掉工具；CLI 和 `/followups pause` 始终可用，
  已经生效的静默同样照旧生效。

## 影子模式（Shadow）

影子模式跑完整条链路——capture、复盘、每道门——但**不投递**：本该发出的消息 append 进发件箱，
而不会发到你手机上。这是在真实的一周里观察「这个安装本来会说什么」的方式，你一条打扰都不会收到。

- **开关**：`followups.py setup --shadow` 打开，`--no-shadow` 关闭。环境变量 `AUTONOMY_SHADOW=1` / `=0`
  无论怎么存都覆盖它（测试容器不改配置就能把某个安装翻上去）。`followups.py shadow` 打印 `{"on": …}`。
- **做了什么**：`send` 照旧在夜间、冷却期、被禁用的类别、超过 3 个 id 或超过 6 行时拒绝——和真发完全一样。
  通过的消息写到 `<HERMES_HOME>/plugin-data/hermes-autonomous/outbox/YYYY-MM-DD.jsonl`，
  每条本该发出的私聊一行 JSON，含 ids、正文、target 和 `"reason": "shadow"`。其余不变：跟进项不记账
  （`sends` 保持 0），但 90 分钟冷却照跑。
- **怎么看**：`followups.py log --timeline`（聊天里 `/followups log --timeline`）把发件箱和跟进表的
  决策按时间从新到旧合并，`--days N` 放宽窗口（默认 7）：

  ```
  2026-12-17 14:05 [shadow] ids 12,15 · ☔ Tokyo tomorrow: 80% chance of rain
  2026-12-17 13:40 [decided] #7 silent — no news on checkup results
  ```

- **两个注意点**：影子模式不记 `sends`，所以之后再关掉影子，这些项照样可以真发；
  `doctor` 在影子开启时会报 `settings.shadow` 为 **WARN**（这是你自己选的状态，所以 `ok` 仍是 true，
  `doctor --fix` 也不会替你关掉——只有 `setup --no-shadow` 能关）。

## 提醒与回音

插件也能做你要的那件事：「过一会儿问一句弄完没，最多问一次」。跟进项上带一个 `contract`（承诺）：
它规定这件事**最多能被说几次**。承诺由代码来守（`DUE_SQL`，也就是到期判定）——
提示词对它没有约束力。

| `contract` | 承诺 | 适用 |
|---|---|---|
| `open`（默认，空值） | 没有承诺：照旧由回访时间决定 | 会自然结束的事，或者你拿不准的 |
| `notice` | 说一次，永不再提 | 兑换码、价格、「明天会下雨」、票什么时候开售 |
| `reminder` | 说一次，再问一次 | 锻炼、交材料、去医院、答应过的事 |

`kind`（`health`、`paperwork`、`trip`、随便写）只是分类标签，**不参与任何判定**；`contract` 才是承诺。
两者独立，所以以后新增一个标签永远不需要新规则。

在哪知道这件事就在哪登记——提醒 job，或者你自己的命令行：

```bash
python3 $PLUGIN/scripts/followups.py remind --key exercise-0618 --subject "morning run" \
  --at +2h --contract reminder
```

`--key` 是稳定标识（带日期）；重复用同一个 key 是**更新**同一条，不会新增一行。
`--contract notice` 就是「只告知、不追问」那种。

**提醒 job 怎么接** —— 两种写法，最后都落在同一条 `remind` 上：

1. **普通 job**（模型介入）：在 prompt 末尾加一行调 `remind`，模型照做，跟进板记下这条承诺。
2. **`no_agent` job**（纯脚本，不花 token）：脚本先 `echo` 出提醒原文，再调 `remind`。

关于封顶有两点要说。它长在 `DUE_SQL`（到期判定）里，不是长在提示词里：到封顶的项**直接不再到期**——
不是被 hold，`send` 会把它拒成 `not_due`。它数的是跟进板记下的发送：`followups.py send` 真正发出去的那条，
或者 job 自己发出、用 `--told` 登记时记下的那条。**job 自己打印或发送提醒时请加 `--told`**
（cron 回复、脚本打印的原文都属于这种），承诺才算上这一条——`notice` 此后就永不再到期。
不加 `--told`，板子会认为还什么都没说，这对「只登记意图」的 job 才是正确的理解。

    python3 $PLUGIN/scripts/followups.py remind --key exercise-0618 --subject "morning run" \
      --at +2h --contract reminder --told --text "该起来动一动了"

复盘提示词里那句「跟上次发的比没有新信息就不重发」仍然保留，它是 job 用别的途径投递时的第二道防线。

## 先在容器里跑一遍

> 想在独立的测试实例上跑一遍再上真机？见 [`TESTBED.md`](TESTBED.md) —— 容器要求、安装、
> 配置、cron、不花模型钱的纯机制测试、冒烟清单，以及五天验收记录模板。

## 它碰了什么（披露）

- **读**：Hermes 的会话库 `~/.hermes/state.db`，只读，且只读属于你 user id（一个或多个）的会话：私聊里的用户与助手消息；群聊、话题（thread）、论坛话题（forum）与频道（channel）会话（含其他成员的消息）仅在打开 `include_groups` 后读取。
- **读**：运行 `doctor` 时（`setup` 结束时也会跑一次）只读 Hermes 的定时任务库 `~/.hermes/cron/jobs.json`，用来找到本插件的 job；读不了时退回 `hermes cron list`。除此之外只读自己的配置。
- **写**：自己的数据目录 `~/.hermes/plugin-data/hermes-autonomous/`（SQLite 跟进表 + `settings.json`，权限 0600；另有一个 `send.lock` 文件）。
- **拷贝**：安装时把两个 cron 脚本（`cron/followup-wake.py`、`cron/followup-digest.py`）复制到 `~/.hermes/scripts/`——由 agent 完成，或你按上面的 `cp` 手动做。job 的 `--script` / `--monitor-script` 就是在这个目录里找的。
- **改自己的 cron job**：`doctor --fix` 会对它认出是本插件的那个 job 执行 `hermes cron edit <id> --monitor-script … --deliver local --failure-deliver origin`。不碰别的 job，不删除、不重建；不带 `--fix` 只报告。
- **网络**：插件代码本身不发任何请求。复盘时 agent 可能用 Hermes 自带工具查天气/价格/新闻——那是 Hermes 的流量，不是这个插件的。
- **Shell**：`/followups` 只用 `sys.executable` 跑一个本地 Python 脚本；cron 那侧也是纯 Python。`followups.py` 只在两处起 `hermes` 子进程：`doctor`（上面说的 `hermes cron list` 兜底，加 `--fix` 时的 `hermes cron edit`），以及 `followups.py send`——门控通过后由它调用 `hermes send` 把消息发到你的私聊。复盘时 agent 会用它的终端工具执行本插件的 helper（`followups.py digest`、`followups.py send`、`followups.py apply` 等）。离线工具 `scripts/decide.py` 会调用 `hermes -z` 跑一次无工具的模型调用——仅当你主动运行它时。不注册 hook、没有后台线程、不绕过审批。
- **凭据**：没有。Telegram id 存在插件自己的 `settings.json`（0600），不读 `.env`、`auth.json` 或钥匙串。
- 无遥测、无统计上报。

## 文档

[English](README.md) · [设计](docs/DESIGN.md)（中文） · [调研](docs/RESEARCH.md)（中文） ·
[判断规范](docs/DECIDER.md)（中文） · [产品拆解](docs/teardown.md)（中文）

已在 Hermes Agent 0.22.2 上验证（`requires_hermes: ">=0.22.2"`）。

MIT。
