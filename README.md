# 开放日报名的免密认证与投递恢复

开放日报名以馆内访客身份领取席位。提供两个合成投递方的观察事件。联系方式使用保留用途域名。 数据只在本地演练使用。

## 组件

| 文件 | 用途 |
| --- | --- |
| `peer.py` | 资料服务：四个来源流与独立收件箱 |
| `identity.py` | 游客档案中的联系方式代次解析 |
| `delivery.py` | 两家投递方回执的归并，保留迟到结果与原请求的关联 |
| `programme.py` | 活动设置、占位、确认与释放 |
| `state.py` | 登录意图、会话、挑战与短时预约资格 |
| `service.py` | 登录、发码与切换、校验、报名和值班员查询 |
| `app.py` | 访客、本地投递与值班员的 HTTP 入口 |

## 运行

使用 Python 3.11 标准库、SQLite 3.40。没有需要下载的 Python 包。资料服务默认监听回环地址。它提供来源观测和独立收件箱。

```sh
python3 peer.py --port 8765 --store intake.sqlite3
```

另开终端启动开放日报名。`--feeds feeds` 按服务运行时钟重放本地样本观察；`--peer` 则从上面的资料服务持续读取。

```sh
python3 app.py --port 8770 --store open-day.sqlite3 --feeds feeds
# 或者：python3 app.py --port 8770 --store open-day.sqlite3 --peer http://127.0.0.1:8765
```

```sh
curl --fail --silent http://127.0.0.1:8765/health
curl --fail --silent http://127.0.0.1:8770/health
python3 -m unittest -v
```

## 容器运行

以下命令从当前目录构建镜像并启动资料服务。镜像固定为 Python 3.11.14，首次构建会取得公开基础镜像。端口仅映射到宿主机的回环地址，收件记录保存在命名卷。

```sh
docker build -t open-day-login-workbench . && \
  docker run --rm -p 127.0.0.1:8765:8765 -v open-day-login-workbench-data:/data open-day-login-workbench
```

报名入口使用同一镜像的另一个命令：

```sh
docker run --rm -p 127.0.0.1:8770:8770 -v open-day-login-workbench-data:/data \
  open-day-login-workbench python3 app.py --host 0.0.0.0 --port 8770 \
  --store /data/open-day.sqlite3 --feeds feeds
```

服务启动后仍可从宿主机查询上述 `/health` 地址。构建镜像后可以独立运行资料和接口测试。

```sh
docker run --rm --network none open-day-login-workbench python3 -m unittest -v
```

## 来源协议

`GET /feeds/<source>` 返回来源对应的 `records` 与最后返回的 `cursor`。`after` 是互不通用的单来源游标，返回比它新的记录。`through` 是本次可观察到的最晚时刻，包含边界，仅由读取方指定。时间是样本共同参考点起算的秒数，`at` 是对方记录的发生时刻，`seen` 是报文到达的时刻。记录按 `seen` 递送，`record` 是来源给出的原始字段。

| 来源 | 记录 |
| --- | --- |
| `programme` | `confirm`、`event`、`hold`、`release` |
| `registry` | `visitor` |
| `spring` | `cancelled`、`queued`、`sent`、`unknown` |
| `willow` | `accepted`、`delivered-to-relay` |

访客稳定识别用 `visitor`。联系方式 `address` 和登记代次分别标明投递目的及当前身份匹配依据。投递方 spring 的原状态 `queued`、`sent`、`cancelled` 分别指已接收、已发送、已明确未发。willow 的 `accepted`、`delivered-to-relay`、`failed-before-send` 按同一组业务含义解释。各方的 `unknown` 表示目前不明。各自请求号独立，`challenge` 是馆方该次发码意图。投递配额按照 `window_s` 表示的滚动窗口约定，暂停区间左闭右开。验证码样本在实际演练发起时由所开发的服务生成，邮箱为本地合成地址。

## 本地收件箱

`POST /inbox/<peer>/<request>` 保存 JSON 对象，返回 202 表示已记下。同一收件方重复提交相同编号和内容时返回同样的回执。同一编号换内容返回 409。`GET /inbox/<peer>/<request>` 可查询收件内容，未登记返回 404。收件箱回执与各来源流提供的业务状态各自独立。

- `spring`。发码请求含目的地址、挑战标识和一次发送的对照编号。
- `willow`。备用投递记录同样引用挑战与发送编号，编号的命名空间独立。

## 开放日报名入口

所有时间以服务启动后的秒数计；本地演练从 0 秒开始。

| 方法与路径 | 用途 |
| --- | --- |
| `POST /open-day/login` | `{"terminal": ...}` 新开登录意图；带 `login` 则在同一终端接续 |
| `POST /open-day/identify` | `{"login","terminal","address"}` 以登记地址开始或接续办理 |
| `POST /open-day/resend` | `{"login","terminal"}` 在同一意图中重新请求投递 |
| `POST /open-day/verify` | `{"login","terminal","code"}` 校验验证码 |
| `POST /open-day/reserve` / `confirm` | `{"login","terminal","grant"}` 为本人预留或确认名额 |
| `GET /open-day/status?login=…&terminal=…` | 访客查询自己的待确认或已确认报名 |
| `GET /desk/requests/<编号>` | 值班员按投递请求号查询 |

`POST /observations` 接受单条 `{"source","kind","record","seen","at","cursor"}`，用于没有上游资料服务时的本地演练。`GET|POST /inbox/<peer>/<request>` 与资料服务含义相同，保存本地投递方收到的报文。

### 办理规则

- 只有唯一当前生效的档案能凭地址开始登录。地址未登记、已停用或由多个档案共用时，界面答复与其他地址完全一致，不透露原因，也不发出任何投递。
- 登录意图与终端会话分开：同一意图内重新请求沿用当前挑战；不同终端各自持有尝试，验证结果不能互换。
- 验证码使用后失效；同一会话重复校验只返回原有资格。猜测次数达到 `guess_limit` 即锁定，并同时作废该码。
- 联系方式代次变化后，已经投递到旧地址的码不能再产生访问；原先已确认的名额仍属原访客，访客查询时可见。
- 常用投递方优先。对方只表示“已接收”时视为未确定：先等待观察，不立刻重发；超过等待时间仍不明才切换到备用方。明确未发时可直接换方。迟到的结果只记到原请求。
- 每次外发都同时计入该联系方式和该活动的滚动窗口上限，未确定的请求也保守计入。
- 暂停窗口内不开新的外发；已经发起的尝试保留到暂停结束之后，访客仍可用已收到的码继续验证。
- 认证换来的短时资格只属于发起验证的那次尝试。资格过期或撞上名额释放时，答复说明是否占位以及应重新办理，而不是再次投递。
- 报名状态以活动流的 `hold`/`confirm`/`release` 为准；重复办理不会为同一游客重复占位。
- 值班员答复只含请求编号、投递方、状态、是否延期、挑战状态、暂停窗口、剩余发送额度与恢复时刻，以及接手步骤；地址与验证码不会出现。
