# 开放日报名的免密认证与投递恢复

开放日报名以馆内访客身份领取席位。提供两个合成投递方的观察事件。联系方式使用保留用途域名。 数据只在本地演练使用。

## 运行

使用 Python 3.11 标准库、SQLite 3.40。没有需要下载的 Python 包。资料服务默认监听回环地址。它提供来源观测和独立收件箱。

```sh
python3 peer.py --port 8765 --store intake.sqlite3
```

另开终端查询可用流，或运行本地资料服务测试。

```sh
curl --fail --silent http://127.0.0.1:8765/health
python3 -m unittest -v
```

## 容器运行

以下命令从当前目录构建镜像并启动资料服务。镜像固定为 Python 3.11.14，首次构建会取得公开基础镜像。端口仅映射到宿主机的回环地址，收件记录保存在命名卷。

```sh
docker build -t open-day-login-workbench . && \
  docker run --rm -p 127.0.0.1:8765:8765 -v open-day-login-workbench-data:/data open-day-login-workbench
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
